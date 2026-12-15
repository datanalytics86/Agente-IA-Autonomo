"""Casos de uso de la API. El status de un lead solo cambia con transition()."""

from __future__ import annotations

import hashlib
import html
import logging
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.catalog import (
    CATEGORIES,
    CATEGORY_SLUGS,
    HIGH_VALUE_CATEGORIES,
    PACKAGES,
    revisions_for,
    split_iva,
    tone_for,
)
from api.deps import PaymentFact, PaymentProvider
from api.errors import ApiError, error_body
from api.present import (
    artifact_dict,
    event_dict,
    lead_dict,
    message_dict,
    order_dict,
    project_dict,
    timeline_dict,
)
from api.schemas import LeadPatch, SettingsIn
from api.security import consent_record, read_baja_token, text_version
from core.config import ENGINE_DIR, get_settings
from core.hitl import needs_value_review
from core.states import STATUSES, TRANSITIONS
from core.states import transition as transition_lead
from core.suppression import (
    _clave_de_lock,
    motivo_es_corregible,
    normalizar_motivo,
    record_opt_out,
    relacion_impide_correccion,
)
from db.models import (
    Approval,
    Artifact,
    DataRequest,
    Event,
    JobRun,
    Lead,
    LeadEvent,
    LlmCall,
    Message,
    Order,
    Payment,
    Project,
    Suppression,
    SuppressionCorrection,
    WebhookEvent,
    new_id,
    utcnow,
)
from db.normalize import CONTACT_KINDS, normalize_contact
from db.repositories import (
    ApprovalRepository,
    DataRequestRepository,
    EventRepository,
    JobRunRepository,
    LeadRepository,
    MessageRepository,
    OrderRepository,
    ProjectRepository,
    SettingsRepository,
    SuppressionRepository,
    _start_of_local_day,
)
from db.session import session_scope
from integrations.email.base import build_transactional_email
from integrations.hosting.base import copy_site, project_slug, resolve_sites_dir

logger = logging.getLogger("api")
_CANALES = frozenset({"telefono", "otro_correo", "presencial", "otro"})
_NOTA_OBLIGATORIA = frozenset({"telefono", "otro"})
_VIAS = frozenset({"panel", "api"})
_RIGHTS = frozenset(
    {"acceso", "rectificacion", "supresion", "oposicion", "portabilidad", "bloqueo"}
)
_PROJECT_STATUSES = frozenset(
    {"intake_pendiente", "en_produccion", "en_revision_cliente", "aprobado", "publicado"}
)
_PAID = frozenset({"approved", "paid"})
_SENT = frozenset({"sent", "manual_sent", "delivered"})


def _packages_view(session: Session) -> list[dict[str, Any]]:
    stored = SettingsRepository(session).get("prices")
    overrides = stored if isinstance(stored, dict) else {}
    rows: list[dict[str, Any]] = []
    for item in PACKAGES:
        price = item["price_clp"]
        if item["code"] in overrides:
            raw = overrides[item["code"]]
            if isinstance(raw, dict):
                raw = raw.get("price_clp", price)
            price = None if raw is None else int(raw)
        rows.append(
            {
                "code": item["code"],
                "name": item["name"],
                "price_clp": price,
                "revisions": item["revisions"],
                "includes": list(item["includes"]),
            }
        )
    return rows


def _price_of(session: Session, code: str) -> int | None:
    for item in _packages_view(session):
        if item["code"] == code:
            value = item["price_clp"]
            return None if value is None else int(value)
    raise ApiError(422, "validation_error", "paquete desconocido")


def default_quotas() -> dict[str, int]:
    settings = get_settings()
    return {
        "scout_daily_limit": settings.scout_daily_limit,
        "diagnose_daily_limit": settings.diagnose_daily_limit,
        "email_outreach_daily_limit": settings.email_outreach_daily_limit,
        "email_outreach_daily_max": settings.email_outreach_daily_max,
    }


def default_prices() -> dict[str, int | None]:
    return {str(item["code"]): item["price_clp"] for item in PACKAGES}


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    return default


def read_settings_view(session: Session) -> dict[str, Any]:
    repo = SettingsRepository(session)
    quotas = repo.get("quotas")
    prices = repo.get("prices")
    rates = repo.get("hitl_response_rate_by_channel")
    clean_rates: dict[str, float] = {}
    if isinstance(rates, dict):
        for key, raw in rates.items():
            try:
                clean_rates[str(key)] = float(raw)
            except (TypeError, ValueError):
                continue
    return {
        "sending_armed": _as_bool(repo.get("sending_armed", False)),
        "app_mode": get_settings().app_mode,
        "quotas": quotas if isinstance(quotas, dict) else default_quotas(),
        "prices": prices if isinstance(prices, dict) else default_prices(),
        "hitl_response_rate_by_channel": clean_rates,
    }


def write_settings(session: Session, email: str, payload: SettingsIn) -> dict[str, Any]:
    repo = SettingsRepository(session)
    repo.put("sending_armed", payload.sending_armed, updated_by=email)
    if payload.quotas is not None:
        repo.put("quotas", payload.quotas, updated_by=email)
    if payload.prices is not None:
        repo.put("prices", payload.prices, updated_by=email)
    if payload.hitl_response_rate_by_channel is not None:
        repo.put(
            "hitl_response_rate_by_channel",
            payload.hitl_response_rate_by_channel,
            updated_by=email,
        )
    return read_settings_view(session)


def _preview_dir(token: str) -> Path:
    return resolve_sites_dir(get_settings()) / "_previews" / project_slug(token)


def _preview_url(token: str) -> str:
    base = get_settings().public_base_url.rstrip("/") or "http://localhost"
    return f"{base}/api/public/proyecto/{token}/preview"


def _write_preview(project: Project, lead: Lead) -> Path:
    dest = _preview_dir(project.portal_token)
    dest.mkdir(parents=True, exist_ok=True)
    business = html.escape(lead.business)
    commune = html.escape(lead.commune or "")
    page = (
        "<!doctype html>\n"
        '<html lang="es-CL">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="robots" content="noindex, nofollow">\n'
        f'<meta name="description" content="Vista previa del sitio de {business}.">\n'
        f"<title>{business}</title>\n"
        "</head>\n"
        "<body>\n"
        "<p>Propuesta no oficial. Vista previa del sitio.</p>\n"
        f"<h1>{business}</h1>\n"
        f"<p>{commune}</p>\n"
        "</body>\n"
        "</html>\n"
    )
    (dest / "index.html").write_text(page, encoding="utf-8")
    return dest


def preview_html(session: Session, token: str) -> str:
    project = project_by_token(session, token)
    path = _preview_dir(project.portal_token) / "index.html"
    if not path.is_file():
        raise ApiError(404, "not_found", "vista previa no encontrada")
    return path.read_text(encoding="utf-8")


def _publish_project(project: Project, lead: Lead | None) -> Path:
    source = _preview_dir(project.portal_token)
    if lead is None:
        raise ApiError(404, "not_found", "el proyecto no tiene lead")
    if not (source / "index.html").is_file():
        _write_preview(project, lead)
    slug = project_slug(lead.business)
    return copy_site(resolve_sites_dir(get_settings()), slug, source)


def _send_diagnostico_mail(session: Session, lead: Lead, email: str) -> None:
    subject = f"Recibimos el diagnóstico de {lead.business}"
    text = (
        f"Recibimos el diagnóstico de {lead.business}. "
        "Puedes agendar una conversación desde el sitio. "
        "Este correo es transaccional y no es una oferta en frío."
    )
    body = f"<p>{html.escape(text)}</p>"
    result = build_transactional_email(get_settings()).send(
        email,
        subject,
        text,
        body,
        {},
        consent=True,
        kind="diagnostico",
    )
    sent = result.status == "sent"
    provider_message_id = None
    if sent:
        provider_message_id = result.provider_message_id or new_id()
        taken = session.scalar(
            select(Message.id).where(Message.provider_message_id == provider_message_id)
        )
        if taken is not None:
            provider_message_id = new_id()
    session.add(
        Message(
            lead_id=lead.id,
            thread_id=lead.id,
            direction="out",
            channel="email_tx",
            status="sent" if sent else "failed",
            subject=subject,
            body_text=text,
            body_html=body,
            provider_message_id=provider_message_id,
            sent_at=datetime.now(UTC) if sent else None,
        )
    )
    session.flush()


def submit_diagnostico(
    session: Session,
    *,
    business: str,
    email: str,
    commune: str,
    category: str,
    consent_text: str,
    website_url: str | None,
    ip: str,
) -> dict[str, str]:
    if category not in CATEGORY_SLUGS:
        raise ApiError(422, "validation_error", "rubro desconocido")
    price = _price_of(session, "landing_esencial") or 0
    lead = Lead(
        source="inbound_diagnostico",
        business=business,
        category=category,
        city="",
        commune=commune,
        website_url=website_url,
        opportunity_score=88 if not website_url else 62,
        contact_email=email,
        contact_email_source_url=f"{get_settings().public_base_url.rstrip('/')}/diagnostico-gratis",
        consent=consent_record("diagnostico", text_version(consent_text), ip),
        status="nuevo",
        estimated_value_clp=price,
        high_value=category in HIGH_VALUE_CATEGORIES,
        tone=tone_for(category),
    )
    LeadRepository(session).add(lead)
    transition_lead(
        session,
        lead,
        "diagnosticado",
        actor="sistema",
        reason="diagnóstico gratis con consentimiento",
    )
    _send_diagnostico_mail(session, lead, email)
    return {"id": lead.id, "status": lead.status}


def submit_contacto(
    session: Session,
    *,
    name: str,
    email: str,
    message: str,
    ip: str,
) -> dict[str, str]:
    lead = Lead(
        source="inbound_contacto",
        business=name,
        category="pendiente",
        city="",
        commune="",
        opportunity_score=0,
        contact_email=email,
        consent=consent_record("contacto", "contacto-v1", ip),
        status="respondio",
        estimated_value_clp=0,
        high_value=False,
        tone="tu",
        diagnosis={"markdown": message, "message": message},
    )
    LeadRepository(session).add(lead)
    session.add(
        Message(
            lead_id=lead.id,
            thread_id=lead.id,
            direction="in",
            channel="web_form",
            status="received",
            body_text=message,
        )
    )
    EventRepository(session).append(
        agent="api",
        level="info",
        message="contacto inbound con consentimiento",
        lead_id=lead.id,
    )
    session.flush()
    return {"id": lead.id, "status": lead.status}


def submit_rights(session: Session, *, kind: str, email: str, details: str) -> dict[str, str]:
    if kind not in _RIGHTS:
        raise ApiError(422, "validation_error", "tipo de solicitud inválido")
    row = DataRequestRepository(session).add(kind=kind, requester_email=email, details=details)
    return {"id": row.id, "status": row.status}


def checkout(
    session: Session,
    provider: PaymentProvider,
    *,
    package_code: str,
    lead_id: str | None,
) -> dict[str, str]:
    price = _price_of(session, package_code)
    if price is None:
        raise ApiError(422, "validation_error", "el paquete se cotiza con revisión humana")
    if not lead_id:
        raise ApiError(422, "validation_error", "falta el lead")
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "lead no encontrado")
    settings = get_settings()
    net, iva, total = split_iva(price, settings.prices_include_iva)
    deposit = total * settings.deposit_percent // 100
    order = Order(
        lead_id=lead.id,
        package_code=package_code,
        amount_clp=net,
        iva_clp=iva,
        total_clp=total,
        deposit_percent=settings.deposit_percent,
        status="pending",
    )
    session.add(order)
    session.flush()
    title = next(item["name"] for item in PACKAGES if item["code"] == package_code)
    preference = provider.create_preference(order.id, str(title), deposit or total)
    order.checkout_url = preference.checkout_url
    order.provider_preference_id = preference.id
    session.add(order)
    if lead.status == "agendado":
        if lead.high_value or needs_value_review(lead.estimated_value_clp):
            transition_lead(
                session,
                lead,
                "revision",
                actor="sistema",
                reason="la propuesta supera el umbral y espera revisión humana",
            )
            session.add(
                Approval(
                    lead_id=lead.id,
                    kind="deal_alto_valor",
                    payload={"order_id": order.id, "package_code": package_code},
                    status="pending",
                )
            )
        else:
            transition_lead(
                session,
                lead,
                "propuesta",
                actor="sistema",
                reason="checkout del paquete elegido",
            )
    session.flush()
    return {"order_id": order.id, "checkout_url": preference.checkout_url}


def apply_baja(session: Session, token: str) -> dict[str, bool]:
    lead = session.get(Lead, read_baja_token(token))
    if lead is None:
        raise ApiError(404, "not_found", "token desconocido")
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    record_opt_out(
        session,
        lead,
        channel="web",
        reason="baja",
        text=f"baja web vía enlace; token_sha256={token_hash}",
        verbatim=True,
    )
    if "opt_out" in TRANSITIONS.get(lead.status, frozenset()):
        transition_lead(session, lead, "opt_out", actor="sistema", reason="baja solicitada")
    EventRepository(session).append(
        agent="api",
        level="info",
        message="baja solicitada",
        lead_id=lead.id,
    )
    return {"ok": True}


def load_demo(session: Session, token: str) -> tuple[int, str | dict[str, Any], bool]:
    artifact = session.scalar(select(Artifact).where(Artifact.public_token == token))
    missing = error_body("not_found", "demo no encontrada")
    if artifact is None:
        return 404, missing, False
    if artifact.expires_at is not None and artifact.expires_at <= datetime.now(UTC):
        return 410, error_body("gone", "la demo expiró"), False
    raw = Path(artifact.path)
    path = raw if raw.is_absolute() else ENGINE_DIR / raw
    if not path.is_file():
        return 404, missing, False
    return 200, path.read_text(encoding="utf-8"), True


def project_by_token(session: Session, token: str) -> Project:
    project = session.scalar(select(Project).where(Project.portal_token == token))
    if project is None:
        raise ApiError(404, "not_found", "proyecto no encontrado")
    return project


def project_public(session: Session, token: str) -> dict[str, Any]:
    project = project_by_token(session, token)
    lead = session.get(Lead, project.lead_id)
    return {
        "status": project.status,
        "business": lead.business if lead is not None else "",
        "revisions_used": project.revisions_used,
        "max_revisions": project.max_revisions,
        "preview_url": project.deploy_url,
    }


def save_intake(session: Session, token: str, payload: dict[str, Any]) -> dict[str, bool]:
    project = project_by_token(session, token)
    project.intake = payload
    lead = session.get(Lead, project.lead_id)
    if lead is not None and lead.status == "pagado":
        transition_lead(
            session,
            lead,
            "en_produccion",
            actor="sistema",
            reason="el cliente envió el intake",
        )
        _write_preview(project, lead)
        transition_lead(
            session,
            lead,
            "en_revision_cliente",
            actor="sistema",
            reason="la vista previa quedó lista",
        )
        session.execute(
            update(Project)
            .where(Project.id == project.id)
            .values(
                status="en_revision_cliente",
                deploy_url=_preview_url(project.portal_token),
                intake=payload,
            )
        )
        session.flush()
        return {"ok": True}
    session.add(project)
    session.flush()
    return {"ok": True}


def save_feedback(session: Session, token: str, text: str) -> dict[str, str]:
    project = project_by_token(session, token)
    current = dict(project.intake) if isinstance(project.intake, dict) else {}
    notes = list(current.get("feedback") or [])
    notes.append({"text": text, "ts": datetime.now(UTC).isoformat()})
    current["feedback"] = notes
    project.intake = current
    if project.revisions_used < project.max_revisions:
        project.revisions_used += 1
        session.add(project)
        session.flush()
        return {"id": project.id, "status": "accepted"}
    session.add(
        Approval(
            lead_id=project.lead_id,
            kind="fuera_de_alcance",
            payload={"text": text},
            status="pending",
        )
    )
    session.add(project)
    session.flush()
    return {"id": project.id, "status": "fuera_de_alcance"}


def approve_project_public(session: Session, token: str) -> dict[str, str]:
    project = project_by_token(session, token)
    lead = session.get(Lead, project.lead_id)
    if lead is not None and lead.status == "en_revision_cliente":
        transition_lead(
            session,
            lead,
            "entregado",
            actor="humano",
            reason="el cliente aprobó el proyecto",
        )
    published = _publish_project(project, lead)
    current = dict(project.intake) if isinstance(project.intake, dict) else {}
    current["published_path"] = str(published)
    session.execute(
        update(Project)
        .where(Project.id == project.id)
        .values(
            status="publicado",
            deploy_url=_preview_url(project.portal_token),
            delivered_at=datetime.now(UTC),
            intake=current,
        )
    )
    session.flush()
    return {"id": project.id, "status": "publicado"}


def domain_authorized(session: Session, domain: str) -> bool:
    try:
        normalized = normalize_contact("domain", domain)
    except ValueError:
        return False
    if not normalized:
        return False
    rows = session.scalars(select(Project).where(Project.domain.is_not(None))).all()
    for project in rows:
        if not project.domain:
            continue
        try:
            current = normalize_contact("domain", project.domain)
        except ValueError:
            continue
        if current == normalized and project.status in {"aprobado", "publicado"}:
            return True
    return False


def _claim_webhook(session: Session, provider: str, event_id: str) -> bool:
    exists = session.scalar(
        select(WebhookEvent.id).where(
            WebhookEvent.provider == provider,
            WebhookEvent.event_id == event_id,
        )
    )
    if exists is not None:
        return False
    session.add(WebhookEvent(provider=provider, event_id=event_id))
    session.flush()
    return True


def _find_lead_id(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("lead_id"), str):
        return str(payload["lead_id"])
    meta = payload.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("lead_id"), str):
        return str(meta["lead_id"])
    nested = payload.get("payload")
    if isinstance(nested, dict):
        return _find_lead_id(nested)
    return None


def _maybe_schedule(session: Session, body: bytes) -> None:
    try:
        import json

        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return
    lead_id = _find_lead_id(payload)
    if not lead_id:
        return
    lead = session.get(Lead, lead_id)
    if lead is None:
        return
    if "agendado" in TRANSITIONS.get(lead.status, frozenset()):
        transition_lead(session, lead, "agendado", actor="webhook", reason="agenda confirmada")


def accept_signed_event(
    session: Session,
    provider: str,
    event_id: str,
    body: bytes,
) -> dict[str, Any]:
    if not _claim_webhook(session, provider, event_id):
        return {"ok": True, "duplicate": True}
    if provider in {"calcom", "calendly"}:
        _maybe_schedule(session, body)
    return {"ok": True, "duplicate": False}


def apply_payment(session: Session, fact: PaymentFact) -> dict[str, Any]:
    existing = session.scalar(
        select(Payment).where(Payment.provider_payment_id == fact.provider_payment_id)
    )
    if existing is not None:
        return {
            "ok": True,
            "duplicate": True,
            "payment_id": existing.id,
            "order_id": existing.order_id,
        }
    order = session.get(Order, fact.order_id) if fact.order_id else None
    if order is None:
        if not fact.lead_id or session.get(Lead, fact.lead_id) is None:
            return {"ok": True, "ignored": True}
        net, iva, total = split_iva(fact.amount_clp, get_settings().prices_include_iva)
        order = Order(
            lead_id=str(fact.lead_id),
            package_code=fact.package_code or "landing_esencial",
            amount_clp=net,
            iva_clp=iva,
            total_clp=total,
            deposit_percent=get_settings().deposit_percent,
            status="pending",
            provider_preference_id=fact.provider_payment_id,
        )
        session.add(order)
        session.flush()
    payment = Payment(
        order_id=order.id,
        provider="mercadopago",
        provider_payment_id=fact.provider_payment_id,
        status=fact.status,
        amount_clp=fact.amount_clp,
        raw=fact.raw or {"id": fact.provider_payment_id, "source": "fetch_payment"},
    )
    try:
        session.add(payment)
        session.flush()
    except IntegrityError:
        session.rollback()
        return {"ok": True, "duplicate": True}
    if not _claim_webhook(session, "mercadopago", fact.provider_payment_id):
        return {"ok": True, "duplicate": True, "payment_id": payment.id, "order_id": order.id}
    if fact.status in _PAID:
        session.execute(update(Order).where(Order.id == order.id).values(status="paid"))
        project = session.scalar(select(Project).where(Project.order_id == order.id))
        if project is None:
            session.add(
                Project(
                    order_id=order.id,
                    lead_id=order.lead_id,
                    status="intake_pendiente",
                    revisions_used=0,
                    max_revisions=revisions_for(order.package_code),
                )
            )
        lead = session.get(Lead, order.lead_id)
        if lead is not None and lead.status == "propuesta":
            transition_lead(
                session,
                lead,
                "pagado",
                actor="webhook",
                reason="pago verificado en el proveedor",
            )
        pending_task = session.scalar(
            select(Approval.id).where(
                Approval.lead_id == order.lead_id,
                Approval.kind == "tarea_manual",
                Approval.status == "pending",
            )
        )
        if pending_task is None:
            session.add(
                Approval(
                    lead_id=order.lead_id,
                    kind="tarea_manual",
                    payload={"note": "emitir documento tributario", "order_id": order.id},
                    status="pending",
                )
            )
    session.flush()
    return {"ok": True, "duplicate": False, "payment_id": payment.id, "order_id": order.id}


def list_leads(
    session: Session,
    *,
    status: str | None,
    q: str | None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    page = 1 if page < 1 else page
    page_size = 20 if page_size < 1 else min(page_size, 100)
    filters: list[Any] = []
    if status:
        filters.append(Lead.status == status)
    if q and q.strip():
        needle = f"%{q.strip().lower()}%"
        filters.append(
            or_(
                func.lower(Lead.business).like(needle),
                func.lower(Lead.commune).like(needle),
                func.lower(func.coalesce(Lead.contact_email, "")).like(needle),
            )
        )
    total = session.scalar(select(func.count()).select_from(Lead).where(*filters)) or 0
    rows = session.scalars(
        select(Lead)
        .where(*filters)
        .order_by(Lead.created_at.desc(), Lead.id.asc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return {
        "items": [lead_dict(row) for row in rows],
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


def lead_detail(session: Session, lead_id: str) -> dict[str, Any]:
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "lead no encontrado")
    events = session.scalars(
        select(LeadEvent).where(LeadEvent.lead_id == lead.id).order_by(LeadEvent.ts.asc())
    ).all()
    messages = session.scalars(
        select(Message).where(Message.lead_id == lead.id).order_by(Message.created_at.asc())
    ).all()
    artifacts = session.scalars(select(Artifact).where(Artifact.lead_id == lead.id)).all()
    detail = lead_dict(lead)
    detail["timeline"] = [timeline_dict(item) for item in events]
    detail["messages"] = [message_dict(item) for item in messages]
    detail["artifacts"] = [artifact_dict(item) for item in artifacts]
    detail["website_audit"] = lead.website_audit
    detail["diagnosis"] = lead.diagnosis
    return detail


def patch_lead(session: Session, lead_id: str, payload: LeadPatch) -> dict[str, Any]:
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "lead no encontrado")
    if "tone" in payload.model_fields_set and payload.tone is not None:
        if payload.tone not in {"tu", "usted"}:
            raise ApiError(422, "validation_error", "tono inválido")
        lead.tone = payload.tone
    if "next_action_at" in payload.model_fields_set:
        lead.next_action_at = payload.next_action_at
    LeadRepository(session).save(lead)
    return lead_dict(lead)


def transition_from_admin(session: Session, lead_id: str, to: str, reason: str) -> dict[str, Any]:
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "lead no encontrado")
    transition_lead(session, lead, to, actor="humano", reason=reason)
    return lead_dict(lead)


def list_approvals(session: Session, status: str | None) -> list[dict[str, Any]]:
    rows = ApprovalRepository(session).list(status=status)
    return [
        {
            "id": row.id,
            "lead_id": row.lead_id,
            "kind": row.kind,
            "status": row.status,
            "payload": row.payload if isinstance(row.payload, dict) else {},
        }
        for row in rows
    ]


def approve_hitl(session: Session, approval_id: str, email: str) -> dict[str, Any]:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise ApiError(404, "not_found", "aprobación no encontrada")
    if approval.status != "pending":
        raise ApiError(409, "conflict", "la aprobación no está pendiente")
    lead = session.get(Lead, approval.lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "lead no encontrado")
    transition_lead(session, lead, "paused_from", actor="humano", reason="aprobación humana")
    session.execute(
        update(Approval)
        .where(Approval.id == approval.id)
        .values(status="approved", decided_by=email, decided_at=utcnow())
    )
    session.flush()
    session.refresh(lead)
    return lead_dict(lead)


def reject_hitl(session: Session, approval_id: str, email: str, note: str | None) -> dict[str, str]:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise ApiError(404, "not_found", "aprobación no encontrada")
    if approval.status != "pending":
        raise ApiError(409, "conflict", "la aprobación no está pendiente")
    session.execute(
        update(Approval)
        .where(Approval.id == approval.id)
        .values(status="rejected", decided_by=email, decided_at=utcnow(), decision_note=note)
    )
    session.flush()
    return {"id": approval.id, "status": "rejected"}


def edit_hitl(
    session: Session,
    approval_id: str,
    email: str,
    *,
    body_text: str | None,
    subject: str | None,
    message_id: str | None,
) -> dict[str, str]:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise ApiError(404, "not_found", "aprobación no encontrada")
    if approval.status not in {"pending", "edited"}:
        raise ApiError(409, "conflict", "la aprobación no se puede editar")
    payload = approval.payload if isinstance(approval.payload, dict) else {}
    target = message_id or payload.get("message_id")
    if not isinstance(target, str) or not target:
        raise ApiError(404, "not_found", "mensaje no encontrado")
    message = session.get(Message, target)
    if message is None or message.lead_id != approval.lead_id:
        raise ApiError(404, "not_found", "mensaje no encontrado")
    values: dict[str, Any] = {"status": "checking"}
    if body_text is not None:
        values["body_text"] = body_text
    if subject is not None:
        values["subject"] = subject
    session.execute(update(Message).where(Message.id == message.id).values(**values))
    session.execute(
        update(Approval)
        .where(Approval.id == approval.id)
        .values(status="edited", decided_by=email, decided_at=utcnow())
    )
    session.flush()
    session.refresh(message)
    return {"id": approval.id, "status": "edited", "message_status": message.status}


def list_messages(session: Session, lead_id: str | None) -> list[dict[str, Any]]:
    rows = MessageRepository(session).list(lead_id=lead_id, limit=200)
    return [message_dict(row) for row in rows]


def manual_queue(session: Session) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(Message)
        .where(
            Message.status == "manual_pending",
            Message.channel.in_(("instagram", "linkedin")),
        )
        .order_by(Message.created_at.asc())
    ).all()
    return [message_dict(row) for row in rows]


def mark_manual_sent(session: Session, message_id: str) -> dict[str, Any]:
    message = session.get(Message, message_id)
    if message is None:
        raise ApiError(404, "not_found", "mensaje no encontrado")
    if message.status != "manual_pending":
        raise ApiError(409, "conflict", "el mensaje no está en la cola manual")
    session.execute(
        update(Message)
        .where(Message.id == message.id)
        .values(status="manual_sent", sent_at=utcnow())
    )
    session.flush()
    session.refresh(message)
    return message_dict(message)


def threads(session: Session) -> list[dict[str, str]]:
    rows = session.scalars(select(Message).order_by(Message.created_at.asc())).all()
    grouped: dict[str, dict[str, str]] = {}
    for row in rows:
        grouped[row.thread_id] = {
            "id": row.thread_id,
            "lead_id": row.lead_id,
            "last_message": row.body_text,
        }
    return list(grouped.values())


def reply_thread(session: Session, thread_id: str, body_text: str) -> dict[str, str]:
    last = session.scalar(
        select(Message).where(Message.thread_id == thread_id).order_by(Message.created_at.desc())
    )
    if last is None:
        raise ApiError(404, "not_found", "hilo no encontrado")
    message = Message(
        lead_id=last.lead_id,
        thread_id=thread_id,
        direction="out",
        channel=last.channel,
        status="checking",
        body_text=body_text,
    )
    session.add(message)
    session.flush()
    return {"id": message.id, "status": message.status}


def _prompt_version(text: str) -> str:
    for line in text.splitlines()[:50]:
        stripped = line.strip()
        if stripped.lower().startswith("version:"):
            return stripped.split(":", 1)[1].strip()
    return ""


def agent_rows(session: Session) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted((ENGINE_DIR / "prompts").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        runs = JobRunRepository(session).list(job=path.stem, limit=1)
        last_run = runs[0] if runs else None
        last_error = last_run.error if last_run is not None and last_run.error else None
        if last_error is None:
            event = session.scalar(
                select(Event)
                .where(Event.agent == path.stem, Event.level == "error")
                .order_by(Event.ts.desc())
                .limit(1)
            )
            if event is not None:
                last_error = event.message
        rows.append(
            {
                "name": path.stem,
                "prompt_name": path.stem,
                "prompt_version": _prompt_version(text),
                "prompt_markdown": text,
                "last_run_at": last_run.started_at.isoformat() if last_run is not None else None,
                "last_error": last_error,
            }
        )
    return rows


_ACTION_JOBS = {
    "scout": "scout",
    "cycle": "pipeline_tick",
    "followups": "followups",
    "digest": "hitl_digest",
}


def enqueue_action(session: Session, name: str, email: str) -> dict[str, str]:
    job = _ACTION_JOBS.get(name)
    if job is None:
        raise ApiError(422, "validation_error", "acción desconocida")
    row = JobRun(job=job, status="queued", processed=0, started_at=utcnow())
    session.add(row)
    session.flush()
    EventRepository(session).append(
        agent="api",
        level="info",
        message=f"job encolado: {name}",
        meta={"job": job, "by": email, "run_id": row.id},
    )
    return {"id": row.id, "status": "queued"}


def list_events(
    session: Session,
    *,
    level: str | None,
    agent: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    capped = 100 if limit < 1 else min(limit, 500)
    stmt = select(Event).order_by(Event.ts.desc()).limit(capped)
    if level:
        stmt = stmt.where(Event.level == level)
    if agent:
        stmt = stmt.where(Event.agent == agent)
    return [event_dict(row) for row in session.scalars(stmt).all()]


def sse_body(session: Session) -> str:
    rows = EventRepository(session).list(limit=1)
    chunks = [": ok\n\n"]
    if rows:
        import json

        chunks.append(f"data: {json.dumps(event_dict(rows[0]), ensure_ascii=False)}\n\n")
    return "".join(chunks)


def metrics(session: Session) -> dict[str, Any]:
    revenue = session.scalar(
        select(func.coalesce(func.sum(Payment.amount_clp), 0)).where(Payment.status.in_(_PAID))
    )
    cost = session.scalar(select(func.coalesce(func.sum(LlmCall.cost_usd), 0)))
    start = _start_of_local_day(datetime.now(UTC))
    tokens = session.scalar(
        select(func.coalesce(func.sum(LlmCall.tokens_in + LlmCall.tokens_out), 0)).where(
            LlmCall.ts >= start
        )
    )
    funnel = dict.fromkeys(sorted(STATUSES), 0)
    grouped = session.execute(select(Lead.status, func.count()).group_by(Lead.status)).all()
    for status_name, count in grouped:
        funnel[str(status_name)] = int(count)
    pipeline: dict[str, int] = {}
    for status_name, count in session.execute(
        select(Order.status, func.count()).group_by(Order.status)
    ):
        pipeline[str(status_name)] = int(count)
    sent: dict[str, int] = {}
    inbound: dict[str, int] = {}
    buckets = session.execute(
        select(Message.channel, Message.direction, Message.status, func.count()).group_by(
            Message.channel, Message.direction, Message.status
        )
    ).all()
    for channel, direction, status_name, count in buckets:
        if direction == "out" and status_name in _SENT:
            sent[str(channel)] = sent.get(str(channel), 0) + int(count)
        if direction == "in" and status_name == "received":
            inbound[str(channel)] = inbound.get(str(channel), 0) + int(count)
    rates = {
        channel: round(inbound.get(channel, 0) / total, 4)
        for channel, total in sent.items()
        if total
    }
    return {
        "revenue_clp": int(revenue or 0),
        "llm_cost_usd": float(Decimal(str(cost or 0))),
        "tokens_today": int(tokens or 0),
        "response_rate_by_channel": rates,
        "funnel": funnel,
        "pipeline": pipeline,
        "quotas": read_settings_view(session)["quotas"],
    }


def list_orders(session: Session) -> list[dict[str, Any]]:
    return [order_dict(row) for row in OrderRepository(session).list(limit=200)]


def list_projects(session: Session) -> list[dict[str, Any]]:
    return [project_dict(row) for row in ProjectRepository(session).list(limit=200)]


def patch_project(session: Session, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    project = session.get(Project, project_id)
    if project is None:
        raise ApiError(404, "not_found", "proyecto no encontrado")
    data = dict(payload)
    new_status = data.pop("status", None)
    for key in ("domain", "deploy_url", "max_revisions", "revisions_used"):
        if key in data:
            setattr(project, key, data[key])
    if "intake" in data:
        project.intake = data["intake"]
    session.add(project)
    session.flush()
    if new_status is not None:
        if new_status not in _PROJECT_STATUSES:
            raise ApiError(422, "validation_error", "estado de proyecto inválido")
        session.execute(update(Project).where(Project.id == project.id).values(status=new_status))
        session.flush()
        session.refresh(project)
    return project_dict(project)


def list_suppression(session: Session) -> list[dict[str, Any]]:
    rows = session.scalars(select(Suppression).order_by(Suppression.created_at.desc())).all()
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "value_hash": row.value_hash,
            "reason": row.reason,
            "source": row.source,
            "origen": row.origen,
            "corrected_at": row.corrected_at.isoformat() if row.corrected_at else None,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


def _fecha_solicitud(raw: datetime | str | None) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    texto = (raw or "").strip() if isinstance(raw, str) else ""
    if not texto:
        raise ApiError(422, "validation_error", "la fecha de la solicitud es obligatoria")
    try:
        parsed = datetime.fromisoformat(texto)
    except ValueError as exc:
        raise ApiError(422, "validation_error", "la fecha de la solicitud es inválida") from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def add_suppression(
    session: Session,
    kind: str,
    value: str,
    reason: str,
    *,
    via: str = "panel",
    actor_email: str = "",
    canal: str | None = None,
    nota: str | None = None,
    correo_origen: str | None = None,
    email: str | None = None,
    place_id: str | None = None,
    solicitado_at: datetime | str | None = None,
) -> dict[str, str]:
    """Alta manual. El origen sale de la vía (panel o api), nunca del cliente.

    El panel es una solicitud del titular: el motivo queda en baja y no se corrige.
    error_operador, duplicado y prueba solo valen en un alta api sin datos de esa solicitud.
    """
    if via not in _VIAS:
        raise ApiError(422, "validation_error", "vía inválida")
    pedido = (reason or "").strip()
    pedido_norm = normalizar_motivo(pedido)
    canal_txt = (canal or "").strip().lower()
    nota_txt = (nota or "").strip()
    solicitud = _hay_solicitud_de_titular(canal_txt, nota_txt, correo_origen, solicitado_at)
    if via == "panel" or solicitud:
        if pedido and pedido_norm != "baja":
            raise ApiError(422, "validation_error", "el alta del titular solo admite motivo baja")
        motivo = "baja"
        if canal_txt not in _CANALES:
            raise ApiError(422, "validation_error", "el canal es obligatorio")
        cuando = _fecha_solicitud(solicitado_at)
        if canal_txt in _NOTA_OBLIGATORIA and not nota_txt:
            raise ApiError(422, "validation_error", "la nota es obligatoria")
        if canal_txt == "otro_correo" and not (correo_origen or "").strip():
            raise ApiError(422, "validation_error", "el correo de origen es obligatorio")
    else:
        if not pedido:
            raise ApiError(422, "validation_error", "el motivo es obligatorio")
        motivo = pedido
        cuando = None
    objetivos = _objetivos_de_alta(kind, value, email, place_id)
    if canal_txt == "otro_correo":
        objetivos.extend(
            _extras_otro_correo(session, correo_origen, email or (value if kind == "email" else ""))
        )
    if not objetivos:
        raise ApiError(422, "validation_error", "el identificador es obligatorio")
    vistos: set[tuple[str, str]] = set()
    ordenados: list[tuple[str, str]] = []
    for tipo, crudo in sorted(
        objetivos, key=lambda item: (item[0], _clave_de_lock(item[0], item[1]))
    ):
        clave = (tipo, crudo.strip().lower())
        if clave in vistos:
            continue
        vistos.add(clave)
        _validar_objetivo(tipo, crudo)
        ordenados.append((tipo, crudo))
    repo = SuppressionRepository(session)
    primera: Suppression | None = None
    for tipo, crudo in ordenados:
        fila = _aplicar_fila(session, repo, tipo, crudo, motivo, via, actor_email)
        primera = primera or fila
    assert primera is not None
    if cuando is not None:
        _auditar_correccion(
            session,
            suppression_id=primera.id,
            actor_email=actor_email,
            motive=canal_txt,
            evidence=f"{cuando.isoformat()} {nota_txt}".strip(),
            result="manual_titular",
        )
    return {"id": primera.id, "value_hash": primera.value_hash}


def _hay_solicitud_de_titular(
    canal: str,
    nota: str,
    correo_origen: str | None,
    solicitado_at: datetime | str | None,
) -> bool:
    if isinstance(solicitado_at, datetime):
        return True
    if isinstance(solicitado_at, str) and solicitado_at.strip():
        return True
    return bool(canal or nota or (correo_origen or "").strip())


def _objetivos_de_alta(
    kind: str,
    value: str,
    email: str | None,
    place_id: str | None,
) -> list[tuple[str, str]]:
    objetivos: list[tuple[str, str]] = []
    correo = (email or "").strip()
    lugar = (place_id or "").strip()
    if correo:
        objetivos.append(("email", correo))
    if lugar:
        objetivos.append(("lead", lugar))
    tipo = (kind or "").strip()
    crudo = (value or "").strip()
    if not objetivos and tipo and crudo:
        objetivos.append((tipo, crudo))
    return objetivos


def _validar_objetivo(kind: str, value: str) -> None:
    if kind not in CONTACT_KINDS:
        raise ApiError(422, "validation_error", "kind de supresión desconocido")
    if kind != "domain":
        return
    from core.suppression import es_sufijo_publico, is_shared_host, normalize_host

    host = normalize_host(value)
    if not host:
        raise ApiError(422, "validation_error", "dominio inválido")
    if es_sufijo_publico(host):
        raise ApiError(422, "validation_error", "sufijo público")
    if is_shared_host(value):
        raise ApiError(422, "validation_error", "el dominio es compartido")


def _aplicar_fila(
    session: Session,
    repo: SuppressionRepository,
    kind: str,
    value: str,
    reason: str,
    via: str,
    actor_email: str,
) -> Suppression:
    """Aplica el alta sin volver corregible una fila que ya no lo es."""
    before = repo.find(kind, value, lock=True)
    row = repo.add(kind, value, reason=reason, source="admin")
    if before is None and not (row.origen or "").strip():
        row.origen = via
        row.reason = reason
        return row
    origen = (row.origen or "").strip().lower()
    if row.corrected_at is not None:
        row.corrected_at = None
        row.corrected_by = None
        _auditar_correccion(
            session,
            suppression_id=row.id,
            actor_email=actor_email,
            motive="realta",
            evidence="",
            result="reactivated",
        )
    if origen in {"", "worker"}:
        if not motivo_es_corregible(reason):
            row.reason = reason
    elif motivo_es_corregible(row.reason) and motivo_es_corregible(reason):
        row.reason = reason
    elif not motivo_es_corregible(reason):
        row.reason = reason
    row.count = int(row.count or 1) + 1
    row.last_at = datetime.now(UTC)
    return row


def _extras_otro_correo(
    session: Session,
    correo_origen: str | None,
    correo_alta: str,
) -> list[tuple[str, str]]:
    from core.suppression import normalize_email

    origen_email = normalize_email(correo_origen or "")
    if "@" not in origen_email:
        raise ApiError(422, "validation_error", "correo de origen inválido")
    extras = [("email", origen_email)]
    alta = normalize_email(correo_alta or "")
    if alta and "@" in alta and alta != origen_email:
        extras.append(("email", alta))
    for lead in session.scalars(select(Lead)).all():
        contacto = normalize_email(lead.contact_email or "")
        if contacto not in {origen_email, alta} or not lead.place_id:
            continue
        extras.append(("lead", lead.place_id))
    return extras


_ID_MAX = 64
_EVIDENCE_MAX = 4_000
_MOTIVE_MAX = 500


def _auditar_correccion(
    session: Session,
    *,
    suppression_id: str,
    actor_email: str,
    motive: str,
    evidence: str,
    result: str,
) -> None:
    session.add(
        SuppressionCorrection(
            suppression_id=suppression_id,
            actor_email=actor_email,
            motive=motive[:_MOTIVE_MAX],
            evidence=evidence[:_EVIDENCE_MAX],
            result=result,
        )
    )
    session.flush()


def _auditar_rechazo(
    *,
    suppression_id: str,
    actor_email: str,
    motive: str,
    evidence: str,
) -> None:
    """Otra conexión: no arrastra writes pendientes de la petición."""
    try:
        with session_scope() as otra:
            _auditar_correccion(
                otra,
                suppression_id=suppression_id[:_ID_MAX],
                actor_email=actor_email,
                motive=motive,
                evidence=evidence,
                result="rejected",
            )
    except Exception as exc:
        logger.error(
            "auditoría de rechazo falló id=%s error=%s",
            suppression_id[:_ID_MAX],
            type(exc).__name__,
        )


def correct_suppression(
    session: Session,
    row_id: str,
    *,
    actor_email: str,
    evidence: str,
    motive: str,
) -> dict[str, bool]:
    """Marca una supresión de operador como corregida. No borra la fila."""
    texto = evidence.strip()
    motivo = motive.strip()
    if len(row_id) > _ID_MAX:
        raise ApiError(422, "validation_error", "id inválido")
    if len(texto) > _EVIDENCE_MAX:
        session.rollback()
        _auditar_rechazo(
            suppression_id=row_id,
            actor_email=actor_email,
            motive=motivo,
            evidence="",
        )
        raise ApiError(422, "validation_error", "la evidencia es demasiado larga")
    if len(motivo) > _MOTIVE_MAX:
        session.rollback()
        _auditar_rechazo(
            suppression_id=row_id,
            actor_email=actor_email,
            motive="",
            evidence="",
        )
        raise ApiError(422, "validation_error", "el motivo es demasiado largo")
    row = SuppressionRepository(session).get_for_update(row_id)

    def rechazar(status: int, code: str, message: str) -> NoReturn:
        session.rollback()
        _auditar_rechazo(
            suppression_id=row_id,
            actor_email=actor_email,
            motive=motivo,
            evidence=texto,
        )
        raise ApiError(status, code, message)

    if row is None:
        rechazar(404, "not_found", "supresión no encontrada")
    if not texto:
        rechazar(422, "validation_error", "la evidencia es obligatoria")
    if not motivo:
        rechazar(422, "validation_error", "el motivo es obligatorio")
    if (row.origen or "").strip().lower() != "api":
        rechazar(422, "validation_error", "solo se corrige un alta interna de la api")
    if row.corrected_at is not None:
        rechazar(422, "validation_error", "la supresión ya está corregida")
    if not motivo_es_corregible(row.reason or ""):
        rechazar(422, "validation_error", "el motivo no es corregible")
    if relacion_impide_correccion(session, row):
        rechazar(422, "validation_error", "no se puede ligar la fila sin una baja del titular")
    row.corrected_at = datetime.now(UTC)
    row.corrected_by = actor_email
    _auditar_correccion(
        session,
        suppression_id=row.id,
        actor_email=actor_email,
        motive=motivo,
        evidence=texto,
        result="accepted",
    )
    return {"corrected": True}


def delete_suppression(session: Session, row_id: str) -> None:
    row = session.get(Suppression, row_id)
    if row is None:
        raise ApiError(404, "not_found", "supresión no encontrada")
    raise ApiError(422, "validation_error", "la lista de supresión es permanente")


def list_data_requests(session: Session) -> list[dict[str, Any]]:
    rows = DataRequestRepository(session).list(limit=200)
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "requester_email": row.requester_email,
            "details": row.details,
            "status": row.status,
            "due_at": row.due_at.isoformat(),
            "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        }
        for row in rows
    ]


def patch_data_request(session: Session, request_id: str, status_name: str) -> dict[str, str]:
    if status_name not in {"open", "done", "rejected"}:
        raise ApiError(422, "validation_error", "estado inválido")
    row = session.get(DataRequest, request_id)
    if row is None:
        raise ApiError(404, "not_found", "solicitud no encontrada")
    values: dict[str, Any] = {"status": status_name}
    if status_name in {"done", "rejected"}:
        values["resolved_at"] = utcnow()
    session.execute(update(DataRequest).where(DataRequest.id == row.id).values(**values))
    session.flush()
    return {"id": row.id, "status": status_name}


def meta_categories() -> list[dict[str, str]]:
    return [
        {"slug": slug, "label": label, "theme": theme, "tone": tone}
        for slug, label, theme, tone in CATEGORIES
    ]


def meta_statuses() -> dict[str, Any]:
    transitions = {name: sorted(targets) for name, targets in TRANSITIONS.items()}
    transitions["revision"] = sorted(set(transitions.get("revision", [])) | {"paused_from"})
    return {"statuses": sorted(STATUSES), "transitions": transitions}


def webhook_event_id(headers: dict[str, str], body: bytes) -> str:
    """svix-id y webhook-id entran en la firma. x-request-id no, y no sirve de id."""
    for key in ("svix-id", "webhook-id"):
        if headers.get(key):
            return headers[key]
    return hashlib.sha256(body).hexdigest()


def resend_secret() -> str:
    return get_settings().resend_webhook_secret.strip()

"""Envíos, secuencia, opt-out y guardia de tasa. Instagram/LinkedIn/WhatsApp no salen."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import DisconnectionError, IntegrityError, OperationalError
from sqlalchemy.orm import Session

from core.compliance import is_opt_out, looks_like_injection
from core.config import get_settings
from core.hitl import channel_should_pause, needs_value_review
from core.states import TRANSITIONS, transition
from core.suppression import es_organismo_publico, is_suppressed, record_opt_out, retirar_organismo
from db.models import Lead, Message, PauseKey, SendPause
from db.repositories import (
    EventRepository,
    LeadRepository,
    MessageRepository,
    SettingsRepository,
)
from worker.approvals import ensure_approval
from worker.copywriter import MANUAL_CHANNELS, outreach_parts
from worker.funnel import queue_outbound
from worker.persist import patch_fields
from worker.ports import InboundMail, JobContext
from worker.schedule import (
    add_business_days,
    after_jitter,
    in_send_window,
    is_business_day,
    jitter_minutes,
    local_date,
    next_window_open,
    start_of_local_day,
)

logger = logging.getLogger("worker")

_OUTREACH = "email_outreach"
_SENT = ("sent", "delivered", "bounced")
_STOP_STATUSES = frozenset(
    {
        "opt_out",
        "perdido",
        "revision",
        "respondio",
        "agendado",
        "propuesta",
        "pagado",
        "en_produccion",
        "en_revision_cliente",
        "entregado",
        "postventa",
    }
)


def _quotas(session: Session) -> dict[str, object]:
    raw = SettingsRepository(session).get("quotas")
    return dict(raw) if isinstance(raw, dict) else {}


def daily_limit(session: Session) -> int:
    quotas = _quotas(session)
    raw = quotas.get("email_outreach_daily_limit")
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        return get_settings().email_outreach_daily_limit
    try:
        return int(raw)
    except ValueError:
        return get_settings().email_outreach_daily_limit


def _save_next(ctx: JobContext, moment: datetime) -> None:
    SettingsRepository(ctx.session).put(
        "next_outreach_at",
        moment.isoformat(),
        updated_by="outreach_send",
    )


def _defer(ctx: JobContext, minutes: int) -> None:
    candidate = ctx.clock.now() + timedelta(minutes=minutes)
    if in_send_window(candidate):
        _save_next(ctx, candidate)
        return
    _save_next(ctx, next_window_open(candidate))


def channel_paused(session: Session, channel: str) -> bool:
    raw = SettingsRepository(session).get("channel_paused")
    return isinstance(raw, dict) and raw.get(channel) is True


def _domain(email: str) -> str:
    if "@" not in email:
        return ""
    return email.split("@", 1)[1].lower().strip()


def _sent_today(session: Session, now: datetime) -> list[Message]:
    start = start_of_local_day(now)
    end = start + timedelta(days=1)
    stmt = select(Message).where(
        Message.channel == _OUTREACH,
        Message.status.in_(_SENT),
        Message.sent_at >= start,
        Message.sent_at < end,
    )
    return list(session.scalars(stmt).all())


def _suppressed(session: Session, lead: Lead) -> bool:
    return is_suppressed(session, lead)


def _stopped(session: Session, lead: Lead) -> bool:
    if lead.status in _STOP_STATUSES:
        return True
    if _suppressed(session, lead):
        return True
    rows = MessageRepository(session).list(lead_id=lead.id, limit=50)
    if any(row.direction == "in" for row in rows):
        return True
    if any(row.status == "bounced" for row in rows):
        return True
    return False


def _can_go(status: str, target: str) -> bool:
    if status == "revision":
        return target in {"perdido", "opt_out"}
    return target in TRANSITIONS.get(status, frozenset())


def job_outreach(ctx: JobContext) -> int:
    _normalize_manual(ctx)
    if not ctx.allow_send:
        _defer(ctx, 30)
        return 0
    if channel_paused(ctx.session, _OUTREACH) or not in_send_window(ctx.clock.now()):
        _defer(ctx, 30)
        return 0
    today = _sent_today(ctx.session, ctx.clock.now())
    if len(today) >= daily_limit(ctx.session):
        _defer(ctx, 30)
        return 0
    used_domains = {_domain(_recipient(ctx.session, item)) for item in today}
    due = MessageRepository(ctx.session).claim_due(now=ctx.clock.now(), limit=50)
    due.sort(key=lambda item: (item.scheduled_at or ctx.clock.now(), item.id))
    for message in due:
        if message.channel in MANUAL_CHANNELS:
            patch_fields(ctx.session, message, status="manual_pending")
            continue
        if message.channel != _OUTREACH or message.direction != "out":
            continue
        if not _approved(message):
            patch_fields(ctx.session, message, status="rejected")
            continue
        lead = LeadRepository(ctx.session).get(message.lead_id)
        if lead is None or not lead.contact_email:
            patch_fields(ctx.session, message, status="blocked")
            continue
        if _blocked_lead(ctx, lead, message):
            continue
        if es_organismo_publico(lead.contact_email, lead.website_url):
            retirar_organismo(ctx.session, lead)
            patch_fields(ctx.session, message, status="blocked")
            EventRepository(ctx.session).append(
                agent="outreach_send",
                level="info",
                message="organismo público, no se envía",
                lead_id=lead.id,
                ts=ctx.clock.now(),
            )
            continue
        domain = _domain(lead.contact_email)
        if domain and domain in used_domains:
            continue
        result = ctx.ports.outreach.send(
            message.id,
            lead.contact_email,
            message.subject or "",
            message.body_text,
            message.body_html or "",
            lead_id=lead.id,
        )
        if result.status == "bounced":
            patch_fields(
                ctx.session,
                message,
                status="bounced",
                sent_at=ctx.clock.now(),
                provider_message_id=result.provider_message_id,
            )
            if _can_go(lead.status, "perdido"):
                transition(ctx.session, lead, "perdido", actor="sistema", reason="rebote")
        elif result.status == "sent":
            patch_fields(
                ctx.session,
                message,
                status="sent",
                sent_at=ctx.clock.now(),
                provider_message_id=result.provider_message_id,
            )
            if lead.status == "pitch_listo":
                transition(
                    ctx.session,
                    lead,
                    "enviado",
                    actor="agente",
                    reason="outreach enviado",
                    checker_approved=True,
                )
        else:
            patch_fields(ctx.session, message, status="blocked")
            _defer(ctx, 5)
            return 0
        EventRepository(ctx.session).append(
            agent="outreach_send",
            level="info",
            message=f"{result.status} {lead.contact_email}",
            lead_id=lead.id,
            ts=ctx.clock.now(),
        )
        minutes = jitter_minutes(ctx.rng, real=ctx.clock.is_real)
        _save_next(ctx, after_jitter(ctx.clock.now(), minutes))
        return 1
    _defer(ctx, 5)
    return 0


def _recipient(session: Session, message: Message) -> str:
    lead = LeadRepository(session).get(message.lead_id)
    if lead is None or not lead.contact_email:
        return ""
    return lead.contact_email


def _approved(message: Message) -> bool:
    result = message.check_result
    return isinstance(result, dict) and result.get("approved") is True


def _blocked_lead(ctx: JobContext, lead: Lead, message: Message) -> bool:
    if needs_value_review(lead.estimated_value_clp) or lead.high_value:
        if _can_go(lead.status, "revision"):
            transition(ctx.session, lead, "revision", actor="agente", reason="deal alto valor")
            ensure_approval(
                ctx.session,
                lead_id=lead.id,
                kind="deal_alto_valor",
                payload={"estimated_value_clp": lead.estimated_value_clp},
            )
        patch_fields(ctx.session, message, status="blocked")
        return True
    if lead.status in {"opt_out", "perdido", "revision"} or _suppressed(ctx.session, lead):
        patch_fields(ctx.session, message, status="blocked")
        return True
    if _stopped(ctx.session, lead) and (message.sequence_step or 1) > 1:
        patch_fields(ctx.session, message, status="blocked")
        return True
    if lead.status not in {"pitch_listo", "enviado"}:
        patch_fields(ctx.session, message, status="blocked")
        return True
    return False


def _normalize_manual(ctx: JobContext) -> None:
    stmt = select(Message).where(
        Message.channel.in_(tuple(MANUAL_CHANNELS)),
        Message.direction == "out",
        Message.status.in_(("queued", "approved", "checking", "sent", "delivered")),
    )
    for message in ctx.session.scalars(stmt).all():
        if message.status in {"sent", "delivered"}:
            patch_fields(ctx.session, message, status="manual_pending", sent_at=None)
        else:
            patch_fields(ctx.session, message, status="manual_pending")


def _clave_de_correo(mail: InboundMail, lead_id: str) -> str:
    """La misma huella que pause_keys: remitente y lead, no el Message-ID solo."""
    return _huella(mail, lead_id)


def _excluir_ack(ctx: JobContext, uid: str) -> None:
    marcar = getattr(ctx.ports.inbound, "excluir_ack", None)
    if callable(marcar):
        marcar(uid)


def _sin_nulos(mail: InboundMail) -> InboundMail:
    from dataclasses import replace

    from core.pausa import sanear

    return replace(
        mail,
        body=sanear(mail.body),
        raw=sanear(mail.raw),
        subject=sanear(mail.subject),
        message_id=sanear(mail.message_id),
        from_email=sanear(mail.from_email),
    )


def apply_inbound(ctx: JobContext, mails: list[InboundMail]) -> int:
    """Opt-out determinista en el mismo tick, antes de cualquier envío.

    Cada correo va en su savepoint: uno malo no revierte a los demás.
    Un error de base transitorio no se marca leído. Uno definitivo abre una pausa.
    """
    handled = 0
    for mail in mails:
        mail = _sin_nulos(mail)
        if "@" not in (mail.from_email or ""):
            hallado = _from_de_cabecera(mail.raw or "")
            if hallado:
                from dataclasses import replace

                mail = replace(mail, from_email=hallado)
        nuevo = (mail.from_email or "").strip()
        if "@" not in nuevo:
            nuevo = ""
        try:
            with ctx.session.begin_nested():
                if nuevo and _leads_por_correo(ctx.session, nuevo):
                    if mail.ilegible:
                        _revisar_sin_correo_claro(ctx, mail, nuevo)
                    elif _aplicar_correo(ctx, mail):
                        handled += 1
                    handled += 1 if mail.ilegible else 0
                    continue
                if nuevo and _es_propio(nuevo):
                    _registro_propio(ctx, mail)
                    handled += 1
                    continue
                if mail.ilegible or not nuevo:
                    _revisar_sin_correo_claro(ctx, mail, nuevo)
                    handled += 1
                    continue
                _respuesta_ajena(ctx, mail, nuevo)
                handled += 1
        except (OperationalError, DisconnectionError) as exc:
            logger.error(
                "inbound transitorio uid=%s error=%s",
                (mail.uid or "")[:64],
                type(exc).__name__,
            )
            _excluir_ack(ctx, mail.uid)
        except Exception as exc:
            logger.error(
                "inbound no aplicó uid=%s error=%s",
                (mail.uid or "")[:64],
                type(exc).__name__,
            )
            if nuevo and _es_propio(nuevo):
                _excluir_ack(ctx, mail.uid)
                continue
            try:
                with ctx.session.begin_nested():
                    _pausar_correo(ctx, mail)
            except Exception as fallo:
                logger.error(
                    "pausa de respaldo falló uid=%s error=%s",
                    (mail.uid or "")[:64],
                    type(fallo).__name__,
                )
                _excluir_ack(ctx, mail.uid)
    return handled


def _crudo(mail: InboundMail) -> str:
    return (mail.raw or mail.body or "")[:4000]


def _pausar_en(
    ctx: JobContext,
    *,
    email: str,
    place_id: str,
    lead_id: str | None,
    mail: InboundMail,
    group_id: str | None = None,
    crear: bool = True,
) -> SendPause | None:
    from core.pausa import abrir

    return abrir(
        ctx.session,
        email=email,
        place_id=place_id,
        raw=_crudo(mail),
        now=ctx.clock.now(),
        lead_id=lead_id,
        group_id=group_id,
        crear=crear,
    )


def _pausa_lead_y_direccion(
    ctx: JobContext,
    mail: InboundMail,
    lead: Lead,
    nuevo: str,
    *,
    crear: bool = True,
) -> SendPause | None:
    from db.models import new_id

    grupo = new_id() if crear else None
    principal = _pausar_en(
        ctx,
        email=lead.contact_email or "",
        place_id=lead.place_id or "",
        lead_id=lead.id,
        mail=mail,
        group_id=grupo,
        crear=crear,
    )
    propio = (lead.contact_email or "").strip().lower()
    if nuevo and nuevo.lower() != propio:
        _pausar_en(
            ctx,
            email=nuevo,
            place_id="",
            lead_id=lead.id,
            mail=mail,
            group_id=grupo,
            crear=crear,
        )
    return principal


def _revisar_sin_correo_claro(ctx: JobContext, mail: InboundMail, nuevo: str) -> None:
    encontrados = _leads_por_correo(ctx.session, nuevo) if nuevo else []
    if not encontrados:
        encontrados = _leads_por_respuesta(ctx.session, mail)
    if encontrados:
        _atender_leads(ctx, mail, nuevo, encontrados)
        return
    if _repetido(ctx, mail, ""):
        return
    if not nuevo:
        logger.error("inbound sin remitente uid=%s", (mail.uid or "")[:64])
    _abrir_con_clave(
        ctx,
        mail,
        "",
        lambda: _pausar_en(ctx, email=nuevo, place_id="", lead_id=None, mail=mail),
    )


def _anotar_llegada(ctx: JobContext, mail: InboundMail, lead: Lead) -> None:
    MessageRepository(ctx.session).add(
        Message(
            lead_id=lead.id,
            thread_id=lead.id,
            direction="in",
            channel=_OUTREACH,
            status="received",
            body_text=mail.body or "",
            intent=mail.intent or "otro",
            provider_message_id=_clave_de_correo(mail, lead.id) or None,
            check_result={"count": 1, "last_at": ctx.clock.now().isoformat()},
            created_at=ctx.clock.now(),
        )
    )


def _respuesta_ajena(ctx: JobContext, mail: InboundMail, nuevo: str) -> None:
    """Otra dirección solo pausa. La baja queda para el vencimiento o /baja."""
    leads = _leads_por_respuesta(ctx.session, mail)
    if not leads:
        if _repetido(ctx, mail, ""):
            return
        _abrir_con_clave(
            ctx,
            mail,
            "",
            lambda: _pausar_en(ctx, email=nuevo, place_id="", lead_id=None, mail=mail),
        )
        return
    _atender_leads(ctx, mail, nuevo, leads)


def _pausar_correo(ctx: JobContext, mail: InboundMail) -> None:
    """Respaldo cuando aplicar el correo falla: pausa, no se pierde el UID."""
    nuevo = (mail.from_email or "").strip()
    if "@" not in nuevo:
        nuevo = _from_de_cabecera(mail.raw or "")
    _revisar_sin_correo_claro(ctx, mail, nuevo if "@" in nuevo else "")


def _remitente(valor: str | None) -> str:
    """Dirección del From, sin el nombre. Vacío si no hay correo."""
    from email.utils import parseaddr

    _, direccion = parseaddr(valor or "")
    direccion = (direccion or "").strip().lower()
    if "@" not in direccion:
        return ""
    return direccion


def _huella(mail: InboundMail, lead_id: str = "") -> str:
    """sha256 del remitente y el Message-ID, por lead. Sin ID, la huella del cuerpo."""
    remitente = _remitente(mail.from_email)
    mensaje = (mail.message_id or "").strip().lower()
    if mensaje.startswith("<") and mensaje.endswith(">") and len(mensaje) > 2:
        mensaje = mensaje[1:-1].strip()
    if mensaje:
        semilla = f"{remitente}\n{mensaje}\n{lead_id}"
    else:
        semilla = "|".join(
            (
                remitente,
                (mail.sent_on or "").strip(),
                (mail.subject or "").strip(),
                (mail.body or mail.raw or "").strip(),
                lead_id,
            )
        )
    return hashlib.sha256(semilla.encode()).hexdigest()


def _clave_vista(session: Session, mail: InboundMail, lead_id: str = "") -> PauseKey | None:
    return session.scalar(select(PauseKey).where(PauseKey.key_hash == _huella(mail, lead_id)))


def _insertar_clave(
    ctx: JobContext, mail: InboundMail, pausa: SendPause | None, lead_id: str
) -> None:
    from db.models import new_id

    ctx.session.add(
        PauseKey(
            id=new_id(),
            key_hash=_huella(mail, lead_id),
            pause_id=pausa.id if pausa is not None else None,
            group_id=pausa.group_id if pausa is not None else None,
        )
    )
    ctx.session.flush()


def _abrir_con_clave(
    ctx: JobContext,
    mail: InboundMail,
    lead_id: str,
    paso: Callable[[], SendPause | None],
) -> None:
    """Pausa y clave en un savepoint. Si la clave choca, no queda la pausa."""
    try:
        with ctx.session.begin_nested():
            _insertar_clave(ctx, mail, paso(), lead_id)
    except IntegrityError:
        _repetido(ctx, mail, lead_id)


def _sumar_pausa(ctx: JobContext, pause_id: str | None) -> None:
    if not pause_id:
        return
    ctx.session.execute(
        update(SendPause)
        .where(SendPause.id == pause_id)
        .values(
            count=func.coalesce(SendPause.count, 1) + 1,
            last_at=ctx.clock.now(),
        )
    )
    pausa = ctx.session.get(SendPause, pause_id)
    if pausa is not None:
        ctx.session.expire(pausa)


def _repetido(ctx: JobContext, mail: InboundMail, lead_id: str = "") -> bool:
    vista = _clave_vista(ctx.session, mail, lead_id)
    if vista is None:
        return False
    _sumar_pausa(ctx, vista.pause_id)
    return True


def _visto(ctx: JobContext, mail: InboundMail, lead: Lead, nuevo: str, ahora: datetime) -> None:
    _ya_llegó(ctx.session, mail, lead, ahora)
    _pausa_lead_y_direccion(ctx, mail, lead, nuevo, crear=False)


def _atender_leads(ctx: JobContext, mail: InboundMail, nuevo: str, leads: list[Lead]) -> None:
    ahora = ctx.clock.now()
    for lead in leads:
        if _clave_vista(ctx.session, mail, lead.id) is not None:
            _visto(ctx, mail, lead, nuevo, ahora)
            continue

        try:
            with ctx.session.begin_nested():
                pausa = _pausa_lead_y_direccion(ctx, mail, lead, nuevo)
                _anotar_llegada(ctx, mail, lead)
                _insertar_clave(ctx, mail, pausa, lead.id)
        except IntegrityError:
            _ya_llegó(ctx.session, mail, lead, ahora)
            _repetido(ctx, mail, lead.id)


def _ya_llegó(session: Session, mail: InboundMail, lead: Lead, now: datetime) -> bool:
    clave = _clave_de_correo(mail, lead.id)
    if not clave:
        return False
    stmt = select(Message).where(
        Message.lead_id == lead.id,
        Message.provider_message_id == clave,
    )
    row = session.scalar(stmt)
    if row is None:
        return False
    info = dict(row.check_result or {})
    info["count"] = int(info.get("count") or 1) + 1
    info["last_at"] = now.isoformat()
    row.check_result = info
    return True


def _aplicar_correo(ctx: JobContext, mail: InboundMail) -> bool:
    leads = _leads_por_correo(ctx.session, mail.from_email)
    if not leads:
        return False
    nuevo = False
    for lead in leads:
        if _ya_llegó(ctx.session, mail, lead, ctx.clock.now()):
            continue
        _aplicar_un_correo(ctx, mail, lead)
        nuevo = True
    return nuevo


def _aplicar_un_correo(
    ctx: JobContext,
    mail: InboundMail,
    lead: Lead,
    *,
    extra_email: str = "",
) -> bool:
    if lead is None:
        return False
    injected = mail.intent == "prompt_injection" or looks_like_injection(mail.body)
    optout = is_opt_out(mail.body) or mail.intent == "opt_out"
    intent = "opt_out" if optout and not injected else mail.intent
    if injected and not optout:
        intent = "otro"
    MessageRepository(ctx.session).add(
        Message(
            lead_id=lead.id,
            thread_id=lead.id,
            direction="in",
            channel=_OUTREACH,
            status="received",
            body_text=mail.body,
            intent=intent,
            provider_message_id=_clave_de_correo(mail, lead.id) or None,
            check_result={"count": 1, "last_at": ctx.clock.now().isoformat()},
            created_at=ctx.clock.now(),
        )
    )
    if optout:
        _suppress(ctx, lead, mail.body, extra_email=extra_email)
        if _can_go(lead.status, "opt_out"):
            transition(ctx.session, lead, "opt_out", actor="sistema", reason="opt-out")
        return True
    if injected:
        EventRepository(ctx.session).append(
            agent="inbound_poll",
            level="warn",
            message="inyección ignorada",
            lead_id=lead.id,
            meta={"obeyed": False},
            ts=ctx.clock.now(),
        )
        return True
    if lead.status == "enviado" and mail.intent in {
        "interesado",
        "pregunta_precio",
        "agendar",
        "fuera_de_oficina",
        "otro",
    }:
        transition(
            ctx.session,
            lead,
            "respondio",
            actor="agente",
            reason=mail.intent,
        )
    return True


def _suppress(ctx: JobContext, lead: Lead, body: str, *, extra_email: str = "") -> None:
    rows = record_opt_out(
        ctx.session,
        lead,
        channel="email",
        reason="opt-out",
        text=body,
        extra_email=extra_email or None,
    )
    moment = ctx.clock.now()
    for row in rows:
        if (row.count or 1) <= 1:
            patch_fields(ctx.session, row, created_at=moment, last_at=moment, count=1)
        else:
            patch_fields(ctx.session, row, last_at=moment)
    EventRepository(ctx.session).append(
        agent="inbound_poll",
        level="info",
        message="opt-out aplicado en el mismo tick",
        lead_id=lead.id,
        meta={"excerpt": body[:120]},
        ts=ctx.clock.now(),
    )


def _direccion(valor: str) -> str:
    texto = (valor or "").strip()
    if "<" in texto and ">" in texto:
        texto = texto.split("<", 1)[1].split(">", 1)[0].strip()
    if "@" not in texto or any(char.isspace() for char in texto):
        return ""
    return texto


def _from_de_cabecera(crudo: str) -> str:
    """From del mensaje de primer nivel. No entra a message/rfc822 ni al cuerpo."""
    from email import message_from_string
    from email.policy import default as policy

    if not (crudo or "").strip():
        return ""
    mensaje = message_from_string(crudo, policy=policy)
    return _direccion(str(mensaje.get("From") or ""))


def _claves_de_mensaje(texto: str) -> set[str]:
    import re

    claves: set[str] = set()
    for token in re.findall(r"<([^<>]+)>", texto):
        bare = token.strip().lower()
        if "@" in bare and not any(char.isspace() for char in bare):
            claves.add(bare)
    for token in texto.replace(",", " ").split():
        bare = token.strip("<>;,").lower()
        if "@" in bare and not any(char.isspace() for char in bare):
            claves.add(bare)
    return claves


def _leads_de_ids(session: Session, claves: set[str]) -> list[Lead]:
    if not claves:
        return []
    variantes = list(claves | {f"<{item}>" for item in claves})
    stmt = select(Message).where(
        Message.direction == "out",
        func.lower(Message.provider_message_id).in_(variantes),
    )
    vistos: list[Lead] = []
    ids: set[str] = set()
    for fila in session.scalars(stmt).all():
        if fila.lead_id in ids:
            continue
        lead = session.get(Lead, fila.lead_id)
        if lead is None:
            continue
        ids.add(fila.lead_id)
        vistos.append(lead)
    return vistos


def _leads_por_respuesta(session: Session, mail: InboundMail) -> list[Lead]:
    """In-Reply-To gana. Si no hay, References puede pausar a varios."""
    directos = _leads_de_ids(session, _claves_de_mensaje(mail.in_reply_to or ""))
    if directos:
        return directos
    return _leads_de_ids(session, _claves_de_mensaje(mail.references or ""))


def _es_propio(email: str) -> bool:
    """Dirección de envío o su dominio. Un host compartido solo calza exacto.

    El correo de un lead no cuenta: solo la config de outreach.
    """
    from core.config import get_settings
    from core.suppression import is_shared_host

    ajustes = get_settings()
    actual = email.strip().lower()
    if "@" not in actual:
        return False
    propios: list[str] = []
    for crudo in (ajustes.outreach_from, ajustes.outreach_imap_user):
        direccion = _direccion(str(crudo or ""))
        if direccion:
            propios.append(direccion.lower())
    if actual in propios:
        return True
    origen = _direccion(str(ajustes.outreach_from or ""))
    if "@" not in origen:
        return False
    dominio = origen.split("@", 1)[1]
    if is_shared_host(dominio):
        return False
    host = actual.split("@", 1)[1]
    return host == dominio or host.endswith("." + dominio)


def _registro_propio(ctx: JobContext, mail: InboundMail) -> None:
    """Cerrado al nacer. Fecha, remitente, Message-ID y clasificación. Sin cuerpo."""
    from db.models import SendPause, new_id

    clave = (mail.message_id or "").strip()
    if not clave:
        clave = hashlib.sha256(
            "|".join(((mail.sent_on or "").strip(), (mail.subject or "").strip())).encode()
        ).hexdigest()
    logger.error("inbound direccion propia uid=%s", (mail.uid or "")[:64])
    ahora = ctx.clock.now()
    previa = ctx.session.scalar(
        select(SendPause).where(
            SendPause.status == "cerrado_interno",
            SendPause.note == "interno",
            SendPause.excerpt == clave,
        )
    )
    if previa is not None:
        previa.count = int(previa.count or 1) + 1
        previa.last_at = ahora
        ctx.session.flush()
        return
    ctx.session.add(
        SendPause(
            id=new_id(),
            raw_text="",
            opened_at=ahora,
            due_at=ahora,
            status="cerrado_interno",
            note="interno",
            excerpt=clave,
            actor_email=(mail.from_email or "").strip().lower(),
            count=1,
            last_at=ahora,
        )
    )
    ctx.session.flush()


def _leads_por_correo(session: Session, email: str) -> list[Lead]:
    target = email.strip().lower()
    if not target:
        return []
    stmt = select(Lead).where(Lead.contact_email == target)
    return list(session.scalars(stmt).all())


def _lead_by_email(session: Session, email: str) -> Lead | None:
    encontrados = _leads_por_correo(session, email)
    return encontrados[0] if encontrados else None


def job_pause_expiry(ctx: JobContext) -> int:
    from core.pausa import ids_vencidas, vencer_una

    hechas = 0
    ahora = ctx.clock.now()
    for row_id in ids_vencidas(ctx.session, ahora):
        try:
            with ctx.session.begin_nested():
                if vencer_una(ctx.session, row_id, ahora):
                    hechas += 1
        except Exception as exc:
            logger.error(
                "vencer pausa id=%s error=%s",
                (row_id or "")[:64],
                type(exc).__name__,
            )
    return hechas


def job_inbound(ctx: JobContext) -> int:
    mails = ctx.ports.inbound.poll()
    handled = apply_inbound(ctx, mails)
    recordar = getattr(ctx.ports.inbound, "recordar", None)
    if callable(recordar):
        recordar(mails)
    return handled


def job_followups(ctx: JobContext) -> int:
    settings = get_settings()
    today = local_date(ctx.clock.now())
    steps = (
        (2, settings.followup_1_business_days),
        (3, settings.followup_2_business_days),
    )
    stmt = select(Message).where(
        Message.channel == _OUTREACH,
        Message.direction == "out",
        Message.sequence_step == 1,
        Message.status.in_(("sent", "delivered")),
    )
    created = 0
    for first in ctx.session.scalars(stmt).all():
        if first.sent_at is None:
            continue
        lead = LeadRepository(ctx.session).get(first.lead_id)
        if lead is None or _stopped(ctx.session, lead):
            continue
        existing = MessageRepository(ctx.session).list(lead_id=lead.id, limit=20)
        have = {item.sequence_step for item in existing}
        sent_day = local_date(first.sent_at)
        for step, days in steps:
            if step in have:
                continue
            if today < add_business_days(sent_day, days):
                continue
            if _suppressed(ctx.session, lead):
                continue
            scheduled = ctx.clock.now()
            if not in_send_window(scheduled):
                scheduled = next_window_open(scheduled)
            subject, text, body_html = outreach_parts(
                business=lead.business,
                commune=lead.commune,
                step=step,
                source=lead.contact_email_source_url,
            )
            queue_outbound(
                ctx,
                lead,
                channel=_OUTREACH,
                subject=subject,
                text=text,
                body_html=body_html,
                step=step,
                scheduled=scheduled,
            )
            created += 1
    return created


def job_response_guard(ctx: JobContext) -> int:
    if channel_paused(ctx.session, _OUTREACH):
        return 0
    sent_rows = list(
        ctx.session.scalars(
            select(Message).where(
                Message.channel == _OUTREACH,
                Message.direction == "out",
                Message.status.in_(_SENT),
            )
        ).all()
    )
    if not sent_rows:
        return 0
    sent_ids = {row.lead_id for row in sent_rows}
    inbound = list(
        ctx.session.scalars(
            select(Message).where(Message.direction == "in", Message.channel == _OUTREACH)
        ).all()
    )
    responded = {row.lead_id for row in inbound if row.lead_id in sent_ids}
    sent_n = len(sent_rows)
    resp_n = len(responded)
    if not channel_should_pause(_OUTREACH, sent_n, resp_n, session=ctx.session):
        return 0
    current = SettingsRepository(ctx.session).get("channel_paused")
    paused = dict(current) if isinstance(current, dict) else {}
    paused[_OUTREACH] = True
    SettingsRepository(ctx.session).put("channel_paused", paused, updated_by="response_rate_guard")
    rate = resp_n / sent_n if sent_n else 0.0
    ensure_approval(
        ctx.session,
        lead_id=sent_rows[0].lead_id,
        kind="tasa_respuesta_baja",
        payload={
            "channel": _OUTREACH,
            "sent": sent_n,
            "responded": resp_n,
            "rate": rate,
        },
    )
    EventRepository(ctx.session).append(
        agent="response_rate_guard",
        level="warn",
        message="canal email_outreach pausado por tasa de respuesta",
        lead_id=sent_rows[0].lead_id,
        meta={"sent": sent_n, "responded": resp_n, "rate": rate},
        ts=ctx.clock.now(),
    )
    return 1


def job_warmup(ctx: JobContext) -> int:
    local = local_date(ctx.clock.now())
    if local.weekday() != 0 or not is_business_day(local):
        return 0
    quotas = _quotas(ctx.session)
    if quotas.get("last_ramp_date") == local.isoformat():
        return 0
    current = daily_limit(ctx.session)
    cap = get_settings().email_outreach_daily_max
    updated = min(cap, current + 5)
    quotas["email_outreach_daily_limit"] = updated
    quotas["last_ramp_date"] = local.isoformat()
    SettingsRepository(ctx.session).put("quotas", quotas, updated_by="warmup_ramp")
    return 1 if updated >= current else 0

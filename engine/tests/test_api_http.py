"""API HTTP contra sqlite temporal. No usa engine/state/agencia.db."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from api.app import create_app
from api.deps import LocalPaymentProvider, PaymentFact
from api.routers.internal import reset_domain_checks
from api.security import hash_password, mercadopago_signature, reset_login_attempts
from core.config import reset_settings
from core.states import transition
from db.models import (
    Approval,
    Artifact,
    Event,
    JobRun,
    Lead,
    LlmCall,
    Message,
    Order,
    Payment,
    Project,
    User,
)
from db.repositories import EventRepository, LeadRepository, MessageRepository, SettingsRepository
from db.session import reset_engine, session_scope

_EMAIL = "admin@example.com"
_PASSWORD = "clave-de-prueba"
_PASSWORD_HASH = hash_password(_PASSWORD)
_MP_SECRET = "mp-test-secret"

_PATHS = {
    "/healthz",
    "/readyz",
    "/api/public/paquetes",
    "/api/public/diagnostico",
    "/api/public/contacto",
    "/api/public/checkout",
    "/api/public/baja",
    "/u/{token}",
    "/api/public/derechos",
    "/demo/{token}",
    "/api/public/proyecto/{token}",
    "/api/public/proyecto/{token}/intake",
    "/api/public/proyecto/{token}/feedback",
    "/api/public/proyecto/{token}/aprobar",
    "/api/public/proyecto/{token}/preview",
    "/pago/fake/{pref_id}",
    "/api/internal/domain-check",
    "/webhooks/mercadopago",
    "/webhooks/calcom",
    "/webhooks/calendly",
    "/webhooks/email",
    "/webhooks/meta",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
    "/api/leads",
    "/api/leads/{id}",
    "/api/approvals",
    "/api/approvals/{id}/approve",
    "/api/approvals/{id}/reject",
    "/api/approvals/{id}/edit",
    "/api/messages",
    "/api/manual-queue",
    "/api/manual-queue/{id}/mark-sent",
    "/api/conversations",
    "/api/conversations/{id}/reply",
    "/api/agents",
    "/api/actions/{name}",
    "/api/events",
    "/api/events/stream",
    "/api/metrics",
    "/api/orders",
    "/api/projects",
    "/api/projects/{id}",
    "/api/settings",
    "/api/compliance/suppression",
    "/api/compliance/data-requests",
    "/api/meta/categories",
    "/api/meta/statuses",
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    db_path = tmp_path / "api.db"
    url = f"sqlite:///{db_path.as_posix()}"
    assert "state/agencia.db" not in url
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_MODE", "demo")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("OUTREACH_ENABLED", "false")
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.setenv("ADMIN_EMAIL", _EMAIL)
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setenv("MP_WEBHOOK_SECRET", _MP_SECRET)
    monkeypatch.setenv("CALCOM_WEBHOOK_SECRET", "cal-test-secret")
    monkeypatch.setenv("CALENDLY_WEBHOOK_SIGNING_KEY", "calendly-test-secret")
    monkeypatch.setenv("META_APP_SECRET", "meta-test-secret")
    monkeypatch.setenv("META_VERIFY_TOKEN", "meta-verify")
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", "whsec-test")
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:8080")
    reset_settings()
    reset_engine()
    reset_login_attempts()
    reset_domain_checks()
    app = create_app()
    with TestClient(app) as test_client:
        with session_scope() as session:
            session.add(User(email=_EMAIL, password_hash=_PASSWORD_HASH))
        test_client.db_url = url  # type: ignore[attr-defined]
        yield test_client
    reset_engine()
    reset_settings()
    reset_login_attempts()
    reset_domain_checks()


_CUANDO = "2026-12-01T15:30:00"


def _alta(kind: str, value: str, reason: str = "baja", **extra: object) -> dict[str, object]:
    cuerpo: dict[str, object] = {
        "kind": kind,
        "value": value,
        "reason": reason,
        "canal": "presencial",
        "solicitado_at": _CUANDO,
    }
    cuerpo.update(extra)
    return cuerpo


def _interna(session: Any, email: str, reason: str = "error_operador") -> str:
    from api.services import add_suppression

    return add_suppression(
        session,
        "email",
        email,
        reason,
        via="api",
        actor_email="svc@example.com",
    )["id"]


def _diag(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "business": "Café Sur",
        "email": "persona@example.com",
        "commune": "Ñuñoa",
        "category": "cafeteria",
        "consent": True,
        "consent_text": "Acepto el tratamiento para el diagnóstico gratuito.",
        "website_url": None,
        "honeypot": "",
        "turnstile_token": "",
    }
    payload.update(overrides)
    return payload


def _login(client: TestClient) -> dict[str, str]:
    response = client.post("/api/auth/login", json={"email": _EMAIL, "password": _PASSWORD})
    assert response.status_code == 200, response.text
    token = client.cookies.get("csrf_token")
    assert token
    return {"X-CSRF-Token": token}


def _lead(session: Any, **overrides: Any) -> Lead:
    data: dict[str, Any] = {
        "source": "outbound_demo",
        "business": "Taller Sur",
        "category": "taller-mecanico",
        "city": "Santiago",
        "commune": "Providencia",
        "opportunity_score": 70,
        "status": "nuevo",
        "estimated_value_clp": 250_000,
        "high_value": False,
        "tone": "tu",
    }
    data.update(overrides)
    return LeadRepository(session).add(Lead(**data))


def _lead_count() -> int:
    with session_scope() as session:
        return int(session.scalar(select(func.count()).select_from(Lead)) or 0)


def _mp_headers(payment_id: str) -> dict[str, str]:
    signature = mercadopago_signature(_MP_SECRET, payment_id, "req-1", "1700000000")
    return {
        "x-signature": signature,
        "x-request-id": "req-1",
        "content-type": "application/json",
    }


def test_openapi_tiene_los_paths_de_f0(client: TestClient) -> None:
    paths = set(client.app.openapi()["paths"])
    assert _PATHS - paths == set()


def test_health_y_ready(client: TestClient) -> None:
    health = client.get("/healthz")
    ready = client.get("/readyz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert ready.status_code == 200
    assert ready.json()["status"] == "ok"
    paquetes = client.get("/api/public/paquetes")
    assert paquetes.status_code == 200
    assert len(paquetes.json()) == 4


def test_readyz_503_si_la_base_falla(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    original = client.db_url  # type: ignore[attr-defined]
    bad = tmp_path / "sin-directorio" / "no.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{bad.as_posix()}")
    reset_settings()
    reset_engine()
    try:
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "not_ready"
    finally:
        monkeypatch.setenv("DATABASE_URL", original)
        reset_settings()
        reset_engine()


def test_ip_privada_no_abre_domain_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.routers.internal import client_may_check

    monkeypatch.delenv("INTERNAL_CHECK_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_CHECK_NETS", raising=False)
    reset_settings()
    assert client_may_check("10.1.2.3", "") is False
    assert client_may_check("127.0.0.1", "") is True
    monkeypatch.setenv("INTERNAL_CHECK_TOKEN", "token-interno")
    reset_settings()
    assert client_may_check("10.1.2.3", "token-interno") is True
    assert client_may_check("10.1.2.3", "otro") is False
    monkeypatch.setenv("INTERNAL_CHECK_NETS", "172.28.10.0/24")
    reset_settings()
    assert client_may_check("172.28.10.10", "") is True
    assert client_may_check("203.0.113.5", "") is False
    reset_settings()


def test_domain_check_no_es_publico_y_tiene_limite(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTERNAL_CHECK_TOKEN", "token-interno")
    monkeypatch.setenv("INTERNAL_CHECK_PER_MINUTE", "2")
    monkeypatch.delenv("INTERNAL_CHECK_NETS", raising=False)
    reset_settings()
    reset_domain_checks()
    with session_scope() as session:
        lead = _lead(session, business="Cliente Sur")
        order = Order(
            lead_id=lead.id,
            package_code="landing_esencial",
            amount_clp=250_000,
            iva_clp=0,
            total_clp=250_000,
            deposit_percent=50,
            status="paid",
        )
        session.add(order)
        session.flush()
        session.add(
            Project(
                order_id=order.id,
                lead_id=lead.id,
                status="publicado",
                max_revisions=1,
                domain="cliente.cl",
            )
        )
    with TestClient(client.app, client=("203.0.113.9", 50000)) as public:
        spoofed = public.get(
            "/api/internal/domain-check",
            params={"domain": "cliente.cl"},
            headers={"x-forwarded-for": "127.0.0.1"},
        )
        assert spoofed.status_code == 404
        allowed = public.get(
            "/api/internal/domain-check",
            params={"domain": "cliente.cl"},
            headers={"x-internal-token": "token-interno"},
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json() == {"allowed": True}
        limited = public.get(
            "/api/internal/domain-check",
            params={"domain": "cliente.cl"},
            headers={"x-internal-token": "token-interno"},
        )
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "rate_limited"
    caddy_path = Path(__file__).resolve().parents[2] / "infra" / "Caddyfile"
    caddy = caddy_path.read_text(encoding="utf-8")
    assert caddy.index("@internal") < caddy.index("@api")
    assert "respond 404" in caddy[caddy.index("@internal") : caddy.index("@api")]
    reset_settings()
    reset_domain_checks()


def test_prod_oculta_docs(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("APP_MODE", "prod")
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'docs.db').as_posix()}")
    reset_settings()
    reset_engine()
    app = create_app()
    with TestClient(app) as prod:
        assert prod.get("/docs").status_code == 404
        assert prod.get("/openapi.json").status_code == 404
        assert prod.get("/healthz").status_code == 200
    reset_settings()
    reset_engine()


def test_login_cookie_y_csrf(client: TestClient) -> None:
    anonymous = client.get("/api/auth/me")
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "unauthenticated"
    denied = client.put("/api/settings", json={"sending_armed": True})
    assert denied.status_code == 401

    login = client.post("/api/auth/login", json={"email": _EMAIL, "password": "no-es"})
    assert login.status_code == 401
    assert login.json()["error"]["code"] == "invalid_credentials"

    ok = client.post("/api/auth/login", json={"email": _EMAIL, "password": _PASSWORD})
    assert ok.status_code == 200
    assert ok.json() == {"email": _EMAIL}
    cookies = ok.headers.get_list("set-cookie")
    session_cookie = next(item for item in cookies if item.lower().startswith("session="))
    csrf_cookie = next(item for item in cookies if item.lower().startswith("csrf_token="))
    assert "httponly" in session_cookie.lower()
    assert "samesite=lax" in session_cookie.lower()
    assert "secure" not in session_cookie.lower()
    assert "httponly" not in csrf_cookie.lower()

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == _EMAIL

    missing = client.put("/api/settings", json={"sending_armed": False})
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "csrf_invalid"

    headers = {"X-CSRF-Token": client.cookies.get("csrf_token")}
    saved = client.put(
        "/api/settings",
        json={"sending_armed": False, "app_mode": "prod"},
        headers=headers,
    )
    assert saved.status_code == 200
    logged_out = client.post("/api/auth/logout", headers=headers)
    assert logged_out.status_code == 204
    assert client.get("/api/auth/me").status_code == 401


def test_baja_suprime_el_email_y_no_el_dominio(client: TestClient) -> None:
    from api.security import make_baja_token
    from db.models import Suppression

    with session_scope() as session:
        lead = _lead(session, contact_email="persona@gmail.com", status="enviado")
        token = make_baja_token(lead.id)
    response = client.post("/api/public/baja", json={"token": token})
    assert response.status_code == 200, response.text
    with session_scope() as session:
        kinds = {row.kind for row in session.scalars(select(Suppression))}
    assert kinds == {"email", "lead"}
    assert "domain" not in kinds


def test_baja_web_guarda_canal_y_hash_del_token_sin_ip(client: TestClient) -> None:
    from api.security import make_baja_token
    from db.models import Suppression

    with session_scope() as session:
        lead = _lead(session, contact_email="persona@estudio.cl", status="enviado")
        token = make_baja_token(lead.id)
    response = client.post(
        "/api/public/baja",
        json={"token": token},
        headers={
            "X-Forwarded-For": "203.0.113.50",
            "User-Agent": "AgentePrueba/9",
        },
    )
    assert response.status_code == 200, response.text
    digest = hashlib.sha256(token.encode()).hexdigest()[:16]
    with session_scope() as session:
        rows = list(session.scalars(select(Suppression)))
    assert rows
    email_row = next(row for row in rows if row.kind == "email")
    assert email_row.source == "web"
    assert email_row.created_at is not None
    assert email_row.detail == f"baja web vía enlace; token_sha256={digest}"
    blob = " ".join(f"{row.source} {row.reason} {row.detail or ''}" for row in rows)
    assert "203.0.113.50" not in blob
    assert "AgentePrueba/9" not in blob


def test_baja_con_punto_final_matchea_el_correo_sin_punto(client: TestClient) -> None:
    from api.security import make_baja_token
    from db.models import Suppression
    from db.repositories import SuppressionRepository

    with session_scope() as session:
        lead = _lead(session, contact_email="Persona@Gmail.com.", status="enviado")
        token = make_baja_token(lead.id)
    response = client.post("/api/public/baja", json={"token": token})
    assert response.status_code == 200, response.text
    with session_scope() as session:
        repo = SuppressionRepository(session)
        assert repo.contains("email", "persona@gmail.com") is True
        assert repo.contains("email", "Persona@Gmail.com.") is True
        assert repo.contains("domain", "gmail.com") is False
        assert repo.contains("domain", "Gmail.com.") is False
        kinds = {row.kind for row in session.scalars(select(Suppression))}
    assert "domain" not in kinds


def test_baja_con_url_invalida_se_guarda(client: TestClient) -> None:
    from api.security import make_baja_token
    from core.suppression import is_suppressed, normalize_host
    from db.repositories import SuppressionRepository

    assert normalize_host("http://[::1") == ""
    with session_scope() as session:
        lead = _lead(
            session,
            contact_email="persona@estudio.cl",
            website_url="http://[::1",
        )
        lead_id = lead.id
        token = make_baja_token(lead.id)
    response = client.post("/api/public/baja", json={"token": token})
    assert response.status_code == 200, response.text
    with session_scope() as session:
        lead = session.get(Lead, lead_id)
        assert lead is not None
        assert is_suppressed(session, lead) is True
        assert SuppressionRepository(session).contains("email", "persona@estudio.cl") is True


def test_baja_de_dominio_propio_tambien_cierra_el_dominio(client: TestClient) -> None:
    from api.security import make_baja_token
    from db.models import Suppression

    with session_scope() as session:
        lead = _lead(
            session,
            contact_email="persona@estudio.cl",
            website_url="www.Estudio.CL.",
            status="enviado",
        )
        token = make_baja_token(lead.id)
    response = client.post("/api/public/baja", json={"token": token})
    assert response.status_code == 200, response.text
    with session_scope() as session:
        kinds = {row.kind for row in session.scalars(select(Suppression))}
    assert kinds == {"email", "lead", "domain"}


def test_admin_rechaza_un_dominio_compartido(client: TestClient) -> None:
    from db.models import Suppression

    headers = _login(client)
    for value in ("gmail.com", "derecho.uchile.cl", "estudio.blogspot.com"):
        response = client.post(
            "/api/compliance/suppression",
            headers=headers,
            json=_alta("domain", value),
        )
        assert response.status_code == 422, response.text
    propio = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("domain", "estudio.cl"),
    )
    assert propio.status_code == 201, propio.text
    borrado = client.delete(
        "/api/compliance/suppression",
        headers=headers,
        params={"id": propio.json()["id"]},
    )
    assert borrado.status_code == 422, borrado.text
    with session_scope() as session:
        assert session.get(Suppression, propio.json()["id"]) is not None


def test_owner_corrige_un_error_y_el_opt_out_no_se_toca(client: TestClient) -> None:
    from core.suppression import is_suppressed, record_opt_out
    from db.models import Suppression, SuppressionCorrection

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "error@estudio.cl")
        _lead(
            session,
            business="Error Operador",
            contact_email="error@estudio.cl",
            place_id="place-correccion-error",
            status="enviado",
        )
    anon = TestClient(client.app)
    sin_sesion = anon.post(
        f"/api/compliance/suppression/{row_id}/correction",
        json={"evidence": "captura del alta equivocada"},
    )
    assert sin_sesion.status_code == 401
    sin_csrf = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers={"X-CSRF-Token": ""},
        json={"evidence": "captura del alta equivocada"},
    )
    assert sin_csrf.status_code == 403
    vacia = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "   "},
    )
    assert vacia.status_code == 422
    assert vacia.json()["error"]["message"] == "la evidencia es obligatoria"
    ok = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "captura del alta equivocada", "motive": "dato mal cargado"},
    )
    assert ok.status_code == 200, ok.text
    with session_scope() as session:
        row = session.get(Suppression, row_id)
        assert row is not None
        assert row.corrected_at is not None
        assert row.corrected_by == _EMAIL
        ficha = type("Ficha", (), {"contact_email": "error@estudio.cl"})()
        assert is_suppressed(session, ficha) is False
        auditoria = list(session.scalars(select(SuppressionCorrection)))
    assert {item.result for item in auditoria} >= {"rejected", "accepted"}
    assert any(item.evidence.strip() == "" and item.result == "rejected" for item in auditoria)

    with session_scope() as session:
        lead = _lead(
            session,
            business="Titular Baja",
            contact_email="titular@estudio.cl",
            place_id="place-correccion-titular",
            status="enviado",
        )
        record_opt_out(session, lead, channel="email", reason="baja")
        titular = session.scalar(
            select(Suppression).where(Suppression.kind == "email", Suppression.source == "email")
        )
        assert titular is not None
        titular_id = titular.id
    negada = client.post(
        f"/api/compliance/suppression/{titular_id}/correction",
        headers=headers,
        json={"evidence": "el operador se equivocó", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "solo se corrige un alta interna de la api"
    with session_scope() as session:
        fila = session.get(Suppression, titular_id)
        assert fila is not None
        assert fila.corrected_at is None
        ficha = type("Ficha", (), {"contact_email": "titular@estudio.cl"})()
        assert is_suppressed(session, ficha) is True
        rechazos = [
            item
            for item in session.scalars(select(SuppressionCorrection))
            if item.suppression_id == titular_id and item.result == "rejected"
        ]
    assert rechazos


def test_una_baja_posterior_reactiva_y_no_se_puede_corregir(client: TestClient) -> None:
    from core.suppression import is_suppressed, record_opt_out
    from db.models import Suppression

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "persona@gmail.com")
        _lead(
            session,
            business="Gmail Posterior",
            contact_email="persona@gmail.com",
            place_id="place-baja-posterior",
            status="enviado",
        )
    corregida = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "alta equivocada", "motive": "dato mal cargado"},
    )
    assert corregida.status_code == 200, corregida.text
    with session_scope() as session:
        lead = session.scalar(select(Lead).where(Lead.contact_email == "persona@gmail.com"))
        assert lead is not None
        assert is_suppressed(session, lead) is False
        record_opt_out(session, lead, channel="email", reason="opt-out", text="basta")
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.corrected_at is None
        assert fila.corrected_by is None
        assert fila.source == "email"
        assert fila.origen == "worker"
        assert fila.reason == "baja"
        assert is_suppressed(session, lead) is True
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "el operador insiste", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "solo se corrige un alta interna de la api"
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.corrected_at is None
        assert is_suppressed(session, type("Ficha", (), {"contact_email": "persona@gmail.com"})())


@pytest.mark.parametrize(
    "reason",
    [
        "opt-out",
        "opt out",
        "opt_out",
        "optout",
        "unsubscribe",
        "no contactar",
        "no-contactar",
        "stop",
        "desconocido",
        "titular pidió no contactar",
    ],
)
def test_motivo_libre_sin_origen_operador_no_se_corrige(client: TestClient, reason: str) -> None:
    headers = _login(client)
    creada = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", f"{reason.split()[0]}@estudio.cl", reason),
    )
    assert creada.status_code == 422, creada.text
    assert creada.json()["error"]["message"] == "el alta del titular solo admite motivo baja"


def test_motivo_de_api_que_no_es_blanco_no_se_corrige(client: TestClient) -> None:
    from db.models import Suppression

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "libre@estudio.cl", "unsubscribe")
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "texto libre no alcanza", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "el motivo no es corregible"
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None and fila.origen == "api" and fila.corrected_at is None


def test_panel_con_motivo_blanco_no_se_corrige(client: TestClient) -> None:
    from db.models import Suppression
    from db.normalize import contact_hash

    headers = _login(client)
    with session_scope() as session:
        fila = Suppression(
            kind="email",
            value_hash=contact_hash("email", "panel-blanco@estudio.cl"),
            reason="error_operador",
            source="admin",
            origen="panel",
        )
        session.add(fila)
        session.flush()
        row_id = fila.id
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "parece un error", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "solo se corrige un alta interna de la api"


def test_mezcla_de_solicitud_y_motivo_blanco_es_422(client: TestClient) -> None:
    headers = _login(client)
    mezcla = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", "mezcla@estudio.cl", "error_operador", canal="presencial"),
    )
    assert mezcla.status_code == 422
    assert mezcla.json()["error"]["message"] == "el alta del titular solo admite motivo baja"
    with session_scope() as session:
        from api.services import add_suppression

        try:
            add_suppression(
                session,
                "email",
                "mezcla-api@estudio.cl",
                "duplicado",
                via="api",
                actor_email="svc@example.com",
                canal="telefono",
                nota="llamó",
                solicitado_at=_CUANDO,
            )
        except Exception as exc:
            assert getattr(exc, "message", "") == "el alta del titular solo admite motivo baja"
        else:
            raise AssertionError("la mezcla tenía que rechazarse")


def test_alta_con_motivo_de_baja_no_vuelve_a_ser_corregible(client: TestClient) -> None:
    from api.services import add_suppression
    from core.suppression import is_suppressed
    from db.models import Suppression

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "sube@estudio.cl", "error_operador")
        add_suppression(
            session,
            "email",
            "sube@estudio.cl",
            "unsubscribe",
            via="api",
            actor_email="svc@example.com",
        )
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "ya no es un error", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "el motivo no es corregible"
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.origen == "api"
        assert fila.reason == "unsubscribe"
        ficha = type("Ficha", (), {"contact_email": "sube@estudio.cl"})()
        assert is_suppressed(session, ficha) is True
        queda_id = _interna(session, "queda@estudio.cl", "baja")
        add_suppression(
            session,
            "email",
            "queda@estudio.cl",
            "error_operador",
            via="api",
            actor_email="svc@example.com",
        )
        fila = session.get(Suppression, queda_id)
        assert fila is not None
        assert fila.origen == "api"
        assert fila.reason == "baja"


def test_baja_del_panel_por_http_repite_el_id(client: TestClient) -> None:
    from db.models import Suppression

    headers = _login(client)
    primero = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", "queda@estudio.cl", "Baja"),
    )
    assert primero.status_code == 201, primero.text
    queda_id = primero.json()["id"]
    despues = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", "queda@estudio.cl", "bája"),
    )
    assert despues.status_code == 201, despues.text
    assert despues.json()["id"] == queda_id
    with session_scope() as session:
        fila = session.get(Suppression, queda_id)
        assert fila is not None
        assert fila.origen == "panel"
        assert fila.reason == "baja"


@pytest.mark.parametrize(
    ("n", "reason"),
    list(
        enumerate(
            [
                "opt-out",
                "opt out",
                "opt_out",
                "optout",
                "unsubscribe",
                "no contactar",
                "no-contactar",
                "stop",
                "desconocido",
                "titular pidió no contactar",
            ]
        )
    ),
)
def test_los_diez_motivos_no_se_corrigen(client: TestClient, n: int, reason: str) -> None:
    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, f"motivo{n}@estudio.cl", reason)
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "no es un error", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "el motivo no es corregible"


def test_fila_existente_sin_origen_no_se_corrige(client: TestClient) -> None:
    from db.models import Suppression
    from db.normalize import contact_hash

    headers = _login(client)
    with session_scope() as session:
        fila = Suppression(
            kind="email",
            value_hash=contact_hash("email", "vieja@estudio.cl"),
            reason="unsubscribe",
            source="admin",
        )
        session.add(fila)
        session.flush()
        row_id = fila.id
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "fila anterior a la columna origen", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "solo se corrige un alta interna de la api"
    with session_scope() as session:
        guardada = session.get(Suppression, row_id)
        assert guardada is not None
        assert guardada.origen is None
        assert guardada.corrected_at is None


def test_realta_de_fila_corregida_vuelve_a_bloquear(client: TestClient) -> None:
    from api.services import add_suppression
    from core.suppression import is_suppressed
    from db.models import Suppression, SuppressionCorrection

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "realta@estudio.cl")
        _lead(
            session,
            business="Realta Estudio",
            contact_email="realta@estudio.cl",
            place_id="place-realta",
            status="enviado",
        )
    ok = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "alta equivocada", "motive": "dato mal cargado"},
    )
    assert ok.status_code == 200, ok.text
    with session_scope() as session:
        otra = add_suppression(
            session,
            "email",
            "realta@estudio.cl",
            "error_operador",
            via="api",
            actor_email="svc@example.com",
        )
    assert otra["id"] == row_id
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.corrected_at is None
        assert fila.origen == "api"
        ficha = type("Ficha", (), {"contact_email": "realta@estudio.cl"})()
        assert is_suppressed(session, ficha) is True
        marcas = [
            item.result
            for item in session.scalars(select(SuppressionCorrection))
            if item.suppression_id == row_id
        ]
    assert "reactivated" in marcas
    lista = client.get("/api/compliance/suppression", headers=headers)
    assert lista.status_code == 200
    publicada = next(item for item in lista.json() if item["id"] == row_id)
    assert publicada["origen"] == "api"
    assert publicada["corrected_at"] is None
    secreto = "evidencia-secreta-que-no-sale"
    largo = client.post(
        "/api/compliance/suppression/" + ("x" * 65) + "/correction",
        headers=headers,
        json={"evidence": secreto},
    )
    assert largo.status_code == 422
    assert largo.json()["error"]["message"] == "id inválido"
    assert secreto not in largo.text


def test_mensaje_entrante_impide_la_correccion(client: TestClient) -> None:
    from db.models import Message, Suppression

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "entro@estudio.cl")
        lead = _lead(
            session,
            business="Entrante",
            contact_email="entro@estudio.cl",
            place_id="place-entrante",
            status="enviado",
        )
        session.add(
            Message(
                lead_id=lead.id,
                thread_id=lead.id,
                direction="in",
                channel="email_outreach",
                status="received",
                body_text="no me escriban",
            )
        )
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "no había respuesta", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "no se puede ligar la fila sin una baja del titular"
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.corrected_at is None


def test_sin_lead_no_se_puede_corregir(client: TestClient) -> None:
    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "huerfano@estudio.cl")
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "no hay ficha", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "no se puede ligar la fila sin una baja del titular"


def test_evento_de_baja_web_impide_la_correccion(client: TestClient) -> None:
    from db.models import Event, Suppression

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "token@estudio.cl")
        lead = _lead(
            session,
            business="Token Web",
            contact_email="token@estudio.cl",
            place_id="place-token-web",
            status="enviado",
        )
        session.add(Event(agent="api", level="info", message="baja solicitada", lead_id=lead.id))
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "no usó el enlace", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "no se puede ligar la fila sin una baja del titular"
    with session_scope() as session:
        assert session.get(Suppression, row_id).corrected_at is None  # type: ignore[union-attr]


def test_alta_otro_correo_en_fila_nueva_y_en_las_tres_ramas(client: TestClient) -> None:
    from datetime import UTC, datetime

    from db.models import Suppression, SuppressionCorrection
    from db.normalize import contact_hash
    from db.repositories import SuppressionRepository

    headers = _login(client)
    with session_scope() as session:
        _lead(
            session,
            business="Otro Correo",
            contact_email="origen@estudio.cl",
            place_id="place-otro-correo",
            status="enviado",
        )
        session.add(
            Suppression(
                kind="email",
                value_hash=contact_hash("email", "panel@estudio.cl"),
                reason="error_operador",
                source="admin",
                origen="panel",
            )
        )
        session.add(
            Suppression(
                kind="email",
                value_hash=contact_hash("email", "worker@estudio.cl"),
                reason="baja",
                source="email",
                origen="worker",
            )
        )
        session.add(
            Suppression(
                kind="email",
                value_hash=contact_hash("email", "corregida@estudio.cl"),
                reason="error_operador",
                source="admin",
                origen="panel",
                corrected_at=datetime.now(UTC),
                corrected_by=_EMAIL,
            )
        )
    casos = (
        ("nueva@estudio.cl", None),
        ("panel@estudio.cl", "panel"),
        ("worker@estudio.cl", "worker"),
        ("corregida@estudio.cl", "panel"),
    )
    for email, origen in casos:
        alta = client.post(
            "/api/compliance/suppression",
            headers=headers,
            json={
                "email": email,
                "canal": "otro_correo",
                "correo_origen": "origen@estudio.cl",
                "solicitado_at": _CUANDO,
                "nota": "llegó desde otra casilla",
                "reason": "baja",
            },
        )
        assert alta.status_code == 201, alta.text
        with session_scope() as session:
            repo = SuppressionRepository(session)
            assert repo.contains("email", email) is True
            assert repo.contains("email", "origen@estudio.cl") is True
            assert repo.contains("lead", "place-otro-correo") is True
            if origen is not None:
                fila = repo.find("email", email)
                assert fila is not None
                assert fila.origen == origen
                if email.startswith("corregida"):
                    assert fila.corrected_at is None
    with session_scope() as session:
        notas = list(
            session.scalars(
                select(SuppressionCorrection).where(
                    SuppressionCorrection.result == "manual_titular"
                )
            )
        )
    assert len(notas) == 4
    assert {item.motive for item in notas} == {"otro_correo"}
    assert all(item.actor_email == _EMAIL for item in notas)
    assert all(_CUANDO in item.evidence for item in notas)


@pytest.mark.parametrize(
    "reason",
    ["error_operador", "Error-Operador", "error operador", "Érror_operador", "duplicado", "prueba"],
)
def test_motivo_blanco_se_corrige(client: TestClient, reason: str) -> None:
    from db.models import Suppression

    headers = _login(client)
    local = reason.split()[0].split("-")[0].lower()
    email = f"{local}@estudio.cl"
    with session_scope() as session:
        row_id = _interna(session, email, reason)
        _lead(
            session,
            business=f"Blanco {local}",
            contact_email=email,
            place_id=f"place-blanco-{local}",
            status="enviado",
        )
    ok = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "estaba mal", "motive": "revisión"},
    )
    assert ok.status_code == 200, ok.text
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None and fila.corrected_at is not None


def test_motivo_vacio_guardado_no_se_corrige(client: TestClient) -> None:
    from db.models import Suppression
    from db.normalize import contact_hash

    headers = _login(client)
    with session_scope() as session:
        fila = Suppression(
            kind="email",
            value_hash=contact_hash("email", "vacio@estudio.cl"),
            reason="",
            source="admin",
            origen="api",
        )
        session.add(fila)
        session.flush()
        row_id = fila.id
        _lead(
            session,
            business="Vacio",
            contact_email="vacio@estudio.cl",
            place_id="place-vacio",
            status="enviado",
        )
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "sin motivo", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "el motivo no es corregible"


def test_vencimiento_revision_por_api_no_se_corrige(client: TestClient) -> None:
    from db.models import Suppression

    headers = _login(client)
    with session_scope() as session:
        row_id = _interna(session, "vence-api@estudio.cl", "vencimiento_revision")
        _lead(
            session,
            business="Vence Api",
            contact_email="vence-api@estudio.cl",
            place_id="place-vence-api",
            status="enviado",
        )
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.origen == "api"
        assert fila.reason == "vencimiento_revision"
    negada = client.post(
        f"/api/compliance/suppression/{row_id}/correction",
        headers=headers,
        json={"evidence": "no era una baja", "motive": "revisión"},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "el motivo no es corregible"
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None and fila.corrected_at is None


def test_motivo_vacio_de_la_correccion_se_rechaza(client: TestClient) -> None:
    from db.models import SuppressionCorrection

    headers = _login(client)
    creada = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", "sinmotivo@estudio.cl"),
    )
    assert creada.status_code == 201, creada.text
    negada = client.post(
        f"/api/compliance/suppression/{creada.json()['id']}/correction",
        headers=headers,
        json={"evidence": "hay evidencia", "motive": "   "},
    )
    assert negada.status_code == 422
    assert negada.json()["error"]["message"] == "el motivo es obligatorio"
    with session_scope() as session:
        rechazo = session.scalar(
            select(SuppressionCorrection).where(SuppressionCorrection.result == "rejected")
        )
        assert rechazo is not None
        assert rechazo.motive == ""


@pytest.mark.parametrize(
    ("cuerpo", "mensaje"),
    [
        ({}, "el canal es obligatorio"),
        ({"canal": "presencial"}, "la fecha de la solicitud es obligatoria"),
        (
            {"canal": "presencial", "solicitado_at": _CUANDO},
            "el identificador es obligatorio",
        ),
        (
            {"canal": "telefono", "solicitado_at": _CUANDO, "email": "a@estudio.cl"},
            "la nota es obligatoria",
        ),
        (
            {"canal": "otro", "solicitado_at": _CUANDO, "email": "a@estudio.cl"},
            "la nota es obligatoria",
        ),
        (
            {
                "canal": "otro_correo",
                "solicitado_at": _CUANDO,
                "email": "a@estudio.cl",
            },
            "el correo de origen es obligatorio",
        ),
    ],
)
def test_alta_manual_sin_un_campo_obligatorio(
    client: TestClient, cuerpo: dict[str, str], mensaje: str
) -> None:
    headers = _login(client)
    respuesta = client.post("/api/compliance/suppression", headers=headers, json=cuerpo)
    assert respuesta.status_code == 422, respuesta.text
    assert respuesta.json()["error"]["message"] == mensaje


def test_el_cliente_no_elige_el_origen_y_la_api_registra_el_actor(client: TestClient) -> None:
    from api.services import add_suppression
    from db.models import Suppression, SuppressionCorrection
    from db.normalize import contact_hash

    headers = _login(client)
    panel = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", "panel@estudio.cl", "baja"),
    )
    assert panel.status_code == 201, panel.text
    falso = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json={**_alta("email", "falso@estudio.cl", "baja"), "origen": "api"},
    )
    assert falso.status_code == 422
    with session_scope() as session:
        fila = session.get(Suppression, panel.json()["id"])
        assert fila is not None and fila.origen == "panel"
        assert session.scalar(select(Suppression).where(Suppression.kind == "email")) is not None
        nota = session.scalar(
            select(SuppressionCorrection).where(SuppressionCorrection.result == "manual_titular")
        )
        assert nota is not None and nota.actor_email == _EMAIL
        add_suppression(
            session,
            "email",
            "servicio@estudio.cl",
            "baja",
            via="api",
            actor_email="servicio@example.com",
            canal="presencial",
            solicitado_at=_CUANDO,
        )
        servicio = session.scalar(
            select(Suppression).where(
                Suppression.value_hash == contact_hash("email", "servicio@estudio.cl")
            )
        )
        assert servicio is not None and servicio.origen == "api"
        auditoria = list(
            session.scalars(
                select(SuppressionCorrection).where(
                    SuppressionCorrection.suppression_id == servicio.id
                )
            )
        )
    assert auditoria and auditoria[0].actor_email == "servicio@example.com"


def test_la_baja_reintenta_un_deadlock(client: TestClient) -> None:
    from sqlalchemy.exc import OperationalError

    import core.suppression as suppression
    from core.suppression import is_suppressed, record_opt_out

    intentos = {"n": 0}
    real = suppression._store

    def flaky(*args: object, **kwargs: object) -> object:
        intentos["n"] += 1
        if intentos["n"] < 3:
            raise OperationalError("deadlock detected", {}, Exception("deadlock"))
        return real(*args, **kwargs)

    with session_scope() as session:
        lead = _lead(
            session,
            business="Deadlock",
            contact_email="deadlock@estudio.cl",
            place_id="place-deadlock",
            status="enviado",
        )
        suppression._store = flaky  # type: ignore[assignment]
        try:
            record_opt_out(session, lead, channel="email", reason="baja", text="basta")
        finally:
            suppression._store = real  # type: ignore[assignment]
        assert intentos["n"] >= 3
        assert is_suppressed(session, lead) is True


def test_fallo_de_auditoria_no_filtra_la_evidencia(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from api import services

    secreto = "EVIDENCIA-SECRETA-NO-LOG"
    headers = _login(client)
    with session_scope() as session:
        _lead(
            session,
            business="Pii",
            contact_email="pii@estudio.cl",
            place_id="place-pii",
            status="enviado",
        )
    creada = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("email", "pii@estudio.cl"),
    )
    assert creada.status_code == 201, creada.text

    def boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(secreto)

    monkeypatch.setattr(services, "session_scope", boom)
    caplog.set_level(logging.ERROR, logger="api")
    respuesta = client.post(
        f"/api/compliance/suppression/{creada.json()['id']}/correction",
        headers=headers,
        json={"evidence": "   ", "motive": secreto},
    )
    assert respuesta.status_code == 422
    assert respuesta.json()["error"]["message"] == "la evidencia es obligatoria"
    assert secreto not in respuesta.text
    assert secreto not in caplog.text
    assert "RuntimeError" in caplog.text


def test_admin_rechaza_el_sufijo_publico_gob_cl(client: TestClient) -> None:
    headers = _login(client)
    gob = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("domain", "gob.cl"),
    )
    assert gob.status_code == 422, gob.text
    assert gob.json()["error"]["message"] == "sufijo público"
    muni = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("domain", "municipalidad.gob.cl"),
    )
    assert muni.status_code == 201, muni.text


def test_admin_rechaza_dominio_que_normaliza_vacio(client: TestClient) -> None:
    headers = _login(client)
    response = client.post(
        "/api/compliance/suppression",
        headers=headers,
        json=_alta("domain", "http://[::1"),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == "dominio inválido"


def test_action_scout_encola_job_run(client: TestClient) -> None:
    headers = _login(client)
    response = client.post("/api/actions/scout", headers=headers)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    with session_scope() as session:
        rows = list(session.scalars(select(JobRun)))
        assert len(rows) == 1
        assert rows[0].id == response.json()["id"]
        assert rows[0].job == "scout"
        assert rows[0].status == "queued"


def test_login_rate_limit_ignora_xff_de_un_cliente_directo(client: TestClient) -> None:
    for index in range(5):
        response = client.post(
            "/api/auth/login",
            json={"email": _EMAIL, "password": "mala"},
            headers={"X-Forwarded-For": f"203.0.113.{index}"},
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/auth/login",
        json={"email": "otro@example.com", "password": "mala"},
        headers={"X-Forwarded-For": "198.51.100.20"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limited"


def test_login_rate_limit_usa_la_ip_del_proxy_conocido(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "testclient")
    reset_settings()
    reset_login_attempts()
    for _ in range(5):
        response = client.post(
            "/api/auth/login",
            json={"email": _EMAIL, "password": "mala"},
            headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.10"},
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/auth/login",
        json={"email": _EMAIL, "password": "clave-distinta"},
        headers={"X-Forwarded-For": "198.51.100.8, 203.0.113.10"},
    )
    assert blocked.status_code == 429
    other = client.post(
        "/api/auth/login",
        json={"email": _EMAIL, "password": "mala"},
        headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.11"},
    )
    assert other.status_code == 401
    reset_settings()
    reset_login_attempts()


def test_dos_diagnosticos_no_chocan_el_id_del_correo(client: TestClient) -> None:
    first = client.post("/api/public/diagnostico", json=_diag())
    second = client.post(
        "/api/public/diagnostico",
        json=_diag(business="Óptica Norte", email="otra@example.com"),
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    with session_scope() as session:
        ids = [
            row.provider_message_id
            for row in session.scalars(select(Message).where(Message.channel == "email_tx"))
        ]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    assert all(item and not str(item).startswith("tx-") for item in ids)


def test_diagnostico_con_consentimiento_crea_lead(client: TestClient) -> None:
    response = client.post("/api/public/diagnostico", json=_diag())
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "diagnosticado"
    with session_scope() as session:
        lead = session.get(Lead, body["id"])
        assert lead is not None
        assert lead.status == "diagnosticado"
        assert lead.source == "inbound_diagnostico"
        assert lead.contact_email == "persona@example.com"
        assert isinstance(lead.consent, dict)
        assert lead.consent["type"] == "diagnostico"
        assert lead.consent["text_version"]
        assert lead.consent["ip_hash"]
        assert "testclient" not in lead.consent["ip_hash"]


def test_diagnostico_sin_consentimiento_es_422(client: TestClient) -> None:
    response = client.post("/api/public/diagnostico", json=_diag(consent=False))
    assert response.status_code == 422
    assert "error" in response.json()
    assert _lead_count() == 0


def test_honeypot_no_crea_lead(client: TestClient) -> None:
    diag = client.post("/api/public/diagnostico", json=_diag(honeypot="http://spam"))
    contact = client.post(
        "/api/public/contacto",
        json={
            "name": "Ana",
            "email": "ana@example.com",
            "message": "hola",
            "consent": True,
            "honeypot": "llena",
        },
    )
    assert diag.status_code == 202
    assert contact.status_code == 202
    assert _lead_count() == 0


def test_turnstile_rechaza_token_invalido(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "secreto-turnstile")
    reset_settings()
    url = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    with respx.mock(assert_all_called=True) as router:
        route = router.post(url).mock(return_value=httpx.Response(200, json={"success": False}))
        response = client.post(
            "/api/public/diagnostico",
            json=_diag(turnstile_token="token-falso"),
        )
        assert response.status_code == 403
        assert route.called
    assert _lead_count() == 0


def test_turnstile_prod_sin_secret_rechaza(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_MODE", "prod")
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "")
    reset_settings()
    response = client.post("/api/public/diagnostico", json=_diag())
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "turnstile_rejected"
    assert _lead_count() == 0


def test_webhook_firma_invalida_es_401(client: TestClient) -> None:
    response = client.post(
        "/webhooks/mercadopago",
        content=b'{"data":{"id":"1"},"transaction_amount":999999}',
        headers={
            "x-signature": "ts=1,v1=deadbeef",
            "x-request-id": "req",
            "content-type": "application/json",
        },
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    with session_scope() as session:
        assert session.scalar(select(func.count()).select_from(Payment)) == 0


def test_calcom_reescrito_con_otro_request_id_es_duplicado(client: TestClient) -> None:
    body = b'{"payload":{"metadata":{"lead_id":"no-existe"}}}'
    digest = hmac.new(b"cal-test-secret", body, hashlib.sha256).hexdigest()
    base = {"x-cal-signature-256": digest, "content-type": "application/json"}
    first = client.post(
        "/webhooks/calcom",
        content=body,
        headers={**base, "x-request-id": "uno"},
    )
    second = client.post(
        "/webhooks/calcom",
        content=body,
        headers={**base, "x-request-id": "dos"},
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["duplicate"] is True


@pytest.mark.parametrize(
    "path",
    ["/webhooks/calcom", "/webhooks/calendly", "/webhooks/email", "/webhooks/meta"],
)
def test_otros_webhooks_rechazan_firma(client: TestClient, path: str) -> None:
    response = client.post(path, content=b"{}", headers={"content-type": "application/json"})
    assert response.status_code == 401


def test_pago_duplicado_no_duplica_payment_ni_order(client: TestClient) -> None:
    with session_scope() as session:
        lead = _lead(session, business="Café Pago")
        lead_id = lead.id
    provider = client.app.state.payment_provider
    assert isinstance(provider, LocalPaymentProvider)
    provider.remember(
        PaymentFact(
            provider_payment_id="pay-1",
            status="approved",
            amount_clp=250_000,
            lead_id=lead_id,
            package_code="landing_esencial",
            raw={"source": "fake"},
        )
    )
    body = b'{"data":{"id":"pay-1"},"status":"rejected","transaction_amount":1}'
    headers = _mp_headers("pay-1")
    first = client.post("/webhooks/mercadopago", content=body, headers=headers)
    second = client.post("/webhooks/mercadopago", content=body, headers=headers)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["duplicate"] is True
    with session_scope() as session:
        payments = list(session.scalars(select(Payment)))
        orders = list(session.scalars(select(Order)))
        assert len(payments) == 1
        assert len(orders) == 1
        assert payments[0].provider_payment_id == "pay-1"
        assert payments[0].amount_clp == 250_000
        assert payments[0].status == "approved"
        assert orders[0].lead_id == lead_id


def test_aprobar_hitl_vuelve_a_paused_from(client: TestClient) -> None:
    headers = _login(client)
    with session_scope() as session:
        lead = _lead(session, status="enviado", business="Óptica Norte")
        transition(session, lead, "revision", actor="humano", reason="revisar deal")
        approval = Approval(
            lead_id=lead.id,
            kind="deal_alto_valor",
            payload={},
            status="pending",
        )
        session.add(approval)
        session.flush()
        approval_id = approval.id
        assert lead.paused_from == "enviado"
    response = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "enviado"
    assert response.json()["paused_from"] is None
    with session_scope() as session:
        stored = session.get(Lead, response.json()["id"])
        assert stored is not None
        assert stored.status == "enviado"
        assert stored.paused_from is None
        row = session.get(Approval, approval_id)
        assert row is not None
        assert row.status == "approved"


def test_editar_deja_el_mensaje_en_checking(client: TestClient) -> None:
    headers = _login(client)
    with session_scope() as session:
        lead = _lead(session, status="revision", paused_from="pitch_listo", business="Spa Luz")
        message = MessageRepository(session).add(
            Message(
                lead_id=lead.id,
                thread_id=lead.id,
                direction="out",
                channel="email_outreach",
                status="approved",
                subject="Hola",
                body_text="texto original",
            )
        )
        approval = Approval(
            lead_id=lead.id,
            kind="compliance",
            payload={"message_id": message.id},
            status="pending",
        )
        session.add(approval)
        session.flush()
        approval_id = approval.id
        message_id = message.id
    response = client.post(
        f"/api/approvals/{approval_id}/edit",
        json={"body_text": "texto editado", "subject": "Nuevo asunto"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    with session_scope() as session:
        message = session.get(Message, message_id)
        approval = session.get(Approval, approval_id)
        lead = session.scalar(select(Lead))
        assert message is not None
        assert message.status == "checking"
        assert message.body_text == "texto editado"
        assert message.subject == "Nuevo asunto"
        assert message.sent_at is None
        assert approval is not None
        assert approval.status == "edited"
        assert lead is not None
        assert lead.status == "revision"


def test_sending_armed_persiste_y_app_mode_es_de_solo_lectura(client: TestClient) -> None:
    headers = _login(client)
    saved = client.put(
        "/api/settings",
        json={"sending_armed": True, "app_mode": "prod", "quotas": {"scout_daily_limit": 3}},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["sending_armed"] is True
    assert saved.json()["app_mode"] == "demo"
    with session_scope() as session:
        assert SettingsRepository(session).get("sending_armed") is True
    again = client.get("/api/settings")
    assert again.json()["sending_armed"] is True
    assert again.json()["app_mode"] == "demo"
    assert again.json()["quotas"]["scout_daily_limit"] == 3


def test_metrics_salen_de_la_base(client: TestClient) -> None:
    _login(client)
    before = client.get("/api/metrics")
    assert before.status_code == 200
    assert before.json()["revenue_clp"] == 0
    assert before.json()["llm_cost_usd"] == 0
    assert before.json()["tokens_today"] == 0
    with session_scope() as session:
        lead = _lead(session, business="Métricas")
        order = Order(
            lead_id=lead.id,
            package_code="landing_esencial",
            amount_clp=1000,
            iva_clp=190,
            total_clp=1190,
            deposit_percent=50,
            status="pending",
        )
        session.add(order)
        session.flush()
        session.add(
            Payment(
                order_id=order.id,
                provider="mercadopago",
                provider_payment_id="p-ok",
                status="approved",
                amount_clp=1190,
                raw={},
            )
        )
        session.add(
            Payment(
                order_id=order.id,
                provider="mercadopago",
                provider_payment_id="p-no",
                status="pending",
                amount_clp=5000,
                raw={},
            )
        )
        session.add(
            LlmCall(
                agent="diagnoser",
                model="grok-4.7",
                prompt_name="diagnoser",
                prompt_version="0",
                tokens_in=20,
                tokens_out=10,
                cost_usd=Decimal("0.40"),
                latency_ms=5,
                ok=True,
                lead_id=lead.id,
            )
        )
    after = client.get("/api/metrics").json()
    assert after["revenue_clp"] == 1190
    assert after["llm_cost_usd"] == pytest.approx(0.4)
    assert after["tokens_today"] == 30
    assert after["funnel"]["nuevo"] == 1


def test_demo_html_y_expirada(client: TestClient, tmp_path: Any) -> None:
    html_path = tmp_path / "demo.html"
    html_path.write_text("<html><body>demo viva</body></html>", encoding="utf-8")
    with session_scope() as session:
        session.add(
            Artifact(
                kind="landing_demo",
                version=1,
                path=str(html_path),
                public_token="viva",
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        session.add(
            Artifact(
                kind="landing_demo",
                version=1,
                path=str(html_path),
                public_token="vieja",
                expires_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
    live = client.get("/demo/viva")
    assert live.status_code == 200
    assert live.headers["x-robots-tag"] == "noindex, nofollow"
    assert "demo viva" in live.text
    dead = client.get("/demo/vieja")
    assert dead.status_code == 410
    assert dead.headers["x-robots-tag"] == "noindex, nofollow"


def test_sse_emite_y_cierra(client: TestClient) -> None:
    _login(client)
    with session_scope() as session:
        EventRepository(session).append(agent="api", level="info", message="hola-sse")
    response = client.get("/api/events/stream")
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    assert response.text.startswith(":")
    assert "hola-sse" in response.text
    with session_scope() as session:
        assert session.scalar(select(func.count()).select_from(Event)) == 1


def test_rutas_admin_de_lectura(client: TestClient) -> None:
    _login(client)
    assert client.get("/api/leads").status_code == 200
    assert client.get("/api/agents").status_code == 200
    assert len(client.get("/api/meta/categories").json()) == 15
    statuses = client.get("/api/meta/statuses").json()
    assert "paused_from" in statuses["transitions"]["revision"]
    assert client.get("/api/orders").status_code == 200
    assert client.get("/api/events").status_code == 200


def test_flujo_publico_diagnostico_hasta_sitio(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    sites = tmp_path / "clientes"
    monkeypatch.setenv("CLIENT_SITES_DIR", str(sites))
    reset_settings()
    health = client.get("/healthz")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert "default-src" in health.headers["content-security-policy"]

    created = client.post(
        "/api/public/diagnostico",
        json=_diag(business="Ferretería Norte", category="ferreteria"),
    )
    assert created.status_code == 202, created.text
    lead_id = created.json()["id"]
    with session_scope() as session:
        mail = session.scalar(select(Message).where(Message.lead_id == lead_id))
        assert mail is not None
        assert mail.channel == "email_tx"
        assert mail.status == "sent"
        assert mail.direction == "out"

    body = json.dumps({"lead_id": lead_id, "triggerEvent": "BOOKING_CREATED"}).encode()
    signature = hmac.new(b"cal-test-secret", body, hashlib.sha256).hexdigest()
    booked = client.post(
        "/webhooks/calcom",
        content=body,
        headers={"x-cal-signature-256": signature, "content-type": "application/json"},
    )
    assert booked.status_code == 200, booked.text
    with session_scope() as session:
        lead = session.get(Lead, lead_id)
        assert lead is not None
        assert lead.status == "agendado"

    checkout = client.post(
        "/api/public/checkout",
        json={"package_code": "landing_esencial", "lead_id": lead_id},
    )
    assert checkout.status_code == 201, checkout.text
    order_id = checkout.json()["order_id"]
    assert "/pago/fake/" in checkout.json()["checkout_url"]
    with session_scope() as session:
        lead = session.get(Lead, lead_id)
        assert lead is not None
        assert lead.status == "propuesta"

    provider = client.app.state.payment_provider
    assert isinstance(provider, LocalPaymentProvider)
    provider.remember(
        PaymentFact(
            provider_payment_id="pay-venta",
            status="approved",
            amount_clp=250_000,
            order_id=order_id,
            lead_id=lead_id,
            package_code="landing_esencial",
        )
    )
    paid = client.post(
        "/webhooks/mercadopago",
        content=b'{"data":{"id":"pay-venta"}}',
        headers=_mp_headers("pay-venta"),
    )
    assert paid.status_code == 200, paid.text
    with session_scope() as session:
        lead = session.get(Lead, lead_id)
        assert lead is not None
        assert lead.status == "pagado"
        project = session.scalar(select(Project).where(Project.lead_id == lead_id))
        assert project is not None
        token = project.portal_token
        note = session.scalar(
            select(Approval).where(
                Approval.lead_id == lead_id,
                Approval.kind == "tarea_manual",
            )
        )
        assert note is not None
        assert note.payload["note"] == "emitir documento tributario"

    intake = client.post(
        f"/api/public/proyecto/{token}/intake",
        json={"objetivo": "Mostrar horario y dirección"},
    )
    assert intake.status_code == 200, intake.text
    preview = client.get(f"/api/public/proyecto/{token}/preview")
    assert preview.status_code == 200, preview.text
    assert preview.headers["x-robots-tag"] == "noindex, nofollow"
    assert "Ferretería Norte" in preview.text
    assert "noindex" in preview.text
    public = client.get(f"/api/public/proyecto/{token}")
    assert public.json()["status"] == "en_revision_cliente"

    approved = client.post(f"/api/public/proyecto/{token}/aprobar")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "publicado"
    with session_scope() as session:
        lead = session.get(Lead, lead_id)
        assert lead is not None
        assert lead.status == "entregado"
        project = session.scalar(select(Project).where(Project.lead_id == lead_id))
        assert project is not None
        assert project.status == "publicado"
    pages = list(sites.rglob("index.html"))
    assert any("Ferretería Norte" in page.read_text(encoding="utf-8") for page in pages)
    assert any(
        page.parent.name != "_previews" and page.parent.parent.name != "_previews" for page in pages
    )


def test_pausa_http_exige_sesion_csrf_nota_y_plazo(client: TestClient) -> None:
    from datetime import UTC, datetime

    from core.pausa import abrir
    from db.models import SendPause

    headers = _login(client)
    with session_scope() as session:
        lead = _lead(
            session,
            business="Pausa HTTP",
            contact_email="pausa-http@estudio.cl",
            place_id="place-pausa-http",
            status="enviado",
        )
        fila = abrir(
            session,
            email="pausa-http@estudio.cl",
            place_id="place-pausa-http",
            raw="texto crudo",
            now=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
            lead_id=lead.id,
        )
        pausa_id = fila.id
        lead_id = lead.id
    anon = TestClient(client.app)
    alta = anon.post(f"/api/compliance/pauses/{pausa_id}/lift", json={"note": "ok"})
    assert alta.status_code == 401
    baja_anon = anon.post(f"/api/compliance/pauses/{pausa_id}/baja", json={})
    assert baja_anon.status_code == 401
    sin_csrf = {"X-CSRF-Token": "no-coincide"}
    assert (
        client.post(
            f"/api/compliance/pauses/{pausa_id}/lift",
            headers=sin_csrf,
            json={"note": "ok"},
        ).status_code
        == 403
    )
    baja_csrf = client.post(
        f"/api/compliance/pauses/{pausa_id}/baja",
        headers=sin_csrf,
        json={},
    )
    assert baja_csrf.status_code == 403
    vacia = client.post(
        f"/api/compliance/pauses/{pausa_id}/lift",
        headers=headers,
        json={"note": "  "},
    )
    assert vacia.status_code == 422
    assert vacia.json()["error"]["message"] == "la nota es obligatoria"
    with session_scope() as session:
        vigente = abrir(
            session,
            email="pausa-levanta@estudio.cl",
            place_id="place-pausa-levanta",
            raw="se va el crudo",
            now=datetime.now(UTC),
            lead_id=_lead(
                session,
                business="Pausa Levanta",
                contact_email="pausa-levanta@estudio.cl",
                place_id="place-pausa-levanta",
                status="enviado",
            ).id,
        )
        vigente_id = vigente.id
    falso = "intruso@example.com"
    levantada = client.post(
        f"/api/compliance/pauses/{vigente_id}/lift",
        headers=headers,
        json={"note": "no es baja", "actor": falso, "actor_email": falso},
    )
    assert levantada.status_code == 200, levantada.text
    with session_scope() as session:
        guardada = session.get(SendPause, vigente_id)
        assert guardada is not None
        assert guardada.status == "levantada"
        assert guardada.actor_email == _EMAIL
        assert guardada.actor_email != falso
        assert guardada.raw_text == ""
    with session_scope() as session:
        guardada = session.get(SendPause, pausa_id)
        assert guardada is not None
        guardada.due_at = datetime(2020, 1, 1, tzinfo=UTC)
    vencida = client.post(
        f"/api/compliance/pauses/{pausa_id}/lift",
        headers=headers,
        json={"note": "tarde"},
    )
    assert vencida.status_code == 422
    assert vencida.json()["error"]["message"] == "la pausa está vencida"
    hecha = client.post(
        f"/api/compliance/pauses/{pausa_id}/baja",
        headers=headers,
        json={"lead_id": lead_id, "actor": falso, "actor_email": falso},
    )
    assert hecha.status_code == 200, hecha.text
    with session_scope() as session:
        guardada = session.get(SendPause, pausa_id)
        assert guardada is not None
        assert guardada.status == "baja"
        assert guardada.raw_text == ""
        assert guardada.actor_email == _EMAIL
        assert guardada.actor_email != falso

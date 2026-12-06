"""Retención L1: cuerpos viejos, clientes intactos y supresión permanente."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from core.config import reset_settings
from core.suppression import is_suppressed
from db.models import Lead, Message, Suppression
from db.repositories import LeadRepository, MessageRepository, SuppressionRepository
from db.session import create_all, reset_engine, session_scope
from worker import retention_l1
from worker.clock import FakeClock
from worker.defaults import build_default_ports
from worker.ports import JobContext, SendResult
from worker.retention_l1 import aplicar, main
from worker.sending import job_outreach

AHORA = datetime(2026, 6, 1, tzinfo=UTC)
_CLIENTES = ("pagado", "en_produccion", "en_revision_cliente", "entregado", "postventa")


class _Caja:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(
        self,
        message_id: str,
        to: str,
        subject: str,
        text: str,
        html: str,
        *,
        lead_id: str = "",
    ) -> SendResult:
        self.sent.append(to)
        return SendResult(status="sent", provider_message_id=f"m-{message_id}")


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> object:
    url = f"sqlite:///{(tmp_path / 'retencion.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("AGENCY_NAME", "Agencia Andina")
    reset_settings()
    reset_engine()
    create_all()
    with session_scope() as current:
        yield current
    reset_settings()
    reset_engine()


def _lead(session: Session, **overrides: object) -> Lead:
    data: dict[str, object] = {
        "source": "outbound_demo",
        "business": "Café Andes",
        "category": "cafeteria",
        "city": "Santiago",
        "commune": "Providencia",
        "opportunity_score": 80,
        "status": "enviado",
        "estimated_value_clp": 350_000,
        "high_value": False,
        "tone": "tu",
        "contact_email": "cafe@andes-ejemplo.cl",
    }
    data.update(overrides)
    return LeadRepository(session).add(Lead(**data))


def _mensaje(session: Session, lead: Lead, *, cuando: datetime, cuerpo: str) -> Message:
    row = Message(
        lead_id=lead.id,
        thread_id=lead.id,
        direction="out",
        channel="email_outreach",
        sequence_step=1,
        status="sent",
        subject="propuesta",
        body_text=cuerpo,
        body_html=f"<p>{cuerpo}</p>",
        intent="interes",
        check_result={"approved": True, "clase": "outreach"},
        created_at=cuando,
        sent_at=cuando,
    )
    session.add(row)
    session.flush()
    return row


def test_retencion_l1_purga_solo_lo_viejo_y_deja_la_supresion(session: Session) -> None:
    viejo = _lead(
        session,
        business="Estudio Viejo",
        contact_email="viejo@estudio.cl",
        place_id="place-l1-viejo",
    )
    reciente = _lead(
        session,
        business="Estudio Reciente",
        contact_email="reciente@estudio.cl",
        place_id="place-l1-reciente",
    )
    cliente = _lead(
        session,
        status="pagado",
        business="Cliente Pago",
        contact_email="cliente@estudio.cl",
        place_id="place-l1-cliente",
    )
    cuerpo_viejo = _mensaje(
        session, viejo, cuando=AHORA - timedelta(days=91), cuerpo="texto de hace 91 días"
    )
    cuerpo_limite = _mensaje(
        session, reciente, cuando=AHORA - timedelta(days=90), cuerpo="texto de hace 90 días"
    )
    justo = _lead(
        session,
        business="Estudio Justo",
        contact_email="justo@estudio.cl",
        place_id="place-l1-89",
    )
    cuerpo_reciente = _mensaje(
        session, justo, cuando=AHORA - timedelta(days=89), cuerpo="texto de hace 89 días"
    )
    cuerpo_cliente = _mensaje(
        session, cliente, cuando=AHORA - timedelta(days=91), cuerpo="texto del cliente"
    )
    fecha = cuerpo_viejo.created_at
    direccion = cuerpo_viejo.direction
    estado = cuerpo_viejo.status
    intent = cuerpo_viejo.intent
    clase = dict(cuerpo_viejo.check_result or {})

    baja = SuppressionRepository(session).add(
        "email",
        "baja@estudio.cl",
        reason="baja",
        source="baja",
    )
    baja.detail = "BAJA. Me llamo Ana y no escriban más."
    session.flush()
    hash_baja = baja.value_hash
    motivo = baja.reason
    creada = baja.created_at

    detalle = baja.detail
    assert aplicar(session, AHORA) == 1
    assert cuerpo_viejo.body_text == "texto de hace 91 días"
    assert baja.detail == detalle

    assert aplicar(session, AHORA, apply=True) == 1
    assert cuerpo_viejo.body_text == ""
    assert cuerpo_viejo.body_html is None
    assert cuerpo_viejo.created_at == fecha
    assert cuerpo_viejo.direction == direccion
    assert cuerpo_viejo.status == estado
    assert cuerpo_viejo.intent == intent
    assert cuerpo_viejo.check_result == clase
    assert cuerpo_limite.body_text == "texto de hace 90 días"
    assert cuerpo_reciente.body_text == "texto de hace 89 días"
    assert cuerpo_cliente.body_text == "texto del cliente"
    guardada = session.get(Suppression, baja.id)
    assert guardada is not None
    assert guardada.value_hash == hash_baja
    assert guardada.reason == motivo
    assert guardada.created_at == creada
    assert guardada.detail == detalle

    assert aplicar(session, AHORA, apply=True) == 0
    assert cuerpo_viejo.body_text == ""
    assert session.get(Suppression, baja.id) is not None

    destino = _lead(
        session,
        business="Estudio Baja",
        contact_email="baja@estudio.cl",
        place_id="place-l1-baja",
    )
    assert is_suppressed(session, destino) is True
    MessageRepository(session).add(
        Message(
            lead_id=destino.id,
            thread_id=destino.id,
            direction="out",
            channel="email_outreach",
            sequence_step=1,
            status="queued",
            subject="hola",
            body_text="otro envío",
            body_html="<p>otro envío</p>",
            check_result={"approved": True},
            scheduled_at=datetime(2026, 3, 3, 12, 0, tzinfo=UTC),
            created_at=AHORA,
        )
    )
    caja = _Caja()
    ports = build_default_ports()
    ports.outreach = caja  # type: ignore[assignment]
    ctx = JobContext(
        session=session,
        clock=FakeClock(datetime(2026, 3, 3, 10, 0, tzinfo=ZoneInfo("America/Santiago"))),
        rng=random.Random(1),
        ports=ports,
        allow_send=True,
    )
    assert job_outreach(ctx) == 0
    assert caja.sent == []
    assert MessageRepository(session).list(lead_id=destino.id)[0].status == "blocked"


def test_retencion_l1_no_deja_enviable_un_queued_vacio(session: Session) -> None:
    lead = _lead(
        session,
        business="Cola Vieja",
        contact_email="cola@estudio.cl",
        place_id="place-l1-cola",
    )
    cuando = AHORA - timedelta(days=91)
    mensaje = Message(
        lead_id=lead.id,
        thread_id=lead.id,
        direction="out",
        channel="email_outreach",
        sequence_step=1,
        status="queued",
        subject="propuesta",
        body_text="todavía en cola",
        body_html="<p>todavía en cola</p>",
        intent="interes",
        check_result={"approved": True, "clase": "outreach"},
        created_at=cuando,
        sent_at=None,
        scheduled_at=cuando,
    )
    session.add(mensaje)
    session.flush()
    assert aplicar(session, AHORA, apply=True) == 1
    assert mensaje.body_text == ""
    assert mensaje.status == "blocked"
    assert mensaje.direction == "out"
    assert mensaje.intent == "interes"
    assert mensaje.check_result == {"approved": True, "clase": "outreach"}
    assert mensaje.created_at == cuando
    caja = _Caja()
    ports = build_default_ports()
    ports.outreach = caja  # type: ignore[assignment]
    ctx = JobContext(
        session=session,
        clock=FakeClock(datetime(2026, 6, 2, 10, 0, tzinfo=ZoneInfo("America/Santiago"))),
        rng=random.Random(1),
        ports=ports,
        allow_send=True,
    )
    assert job_outreach(ctx) == 0
    assert caja.sent == []
    assert aplicar(session, AHORA, apply=True) == 0


def test_main_sin_apply_no_escribe_y_con_apply_purga(
    session: Session, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Reloj:
        @staticmethod
        def now(tz: object = None) -> datetime:
            return AHORA

    monkeypatch.setattr(retention_l1, "datetime", _Reloj)
    lead = _lead(
        session,
        business="Estudio Main",
        contact_email="main@estudio.cl",
        place_id="place-l1-main",
    )
    mensaje = _mensaje(
        session, lead, cuando=AHORA - timedelta(days=91), cuerpo="texto que main puede purgar"
    )
    session.commit()
    assert main([]) == 0
    assert "retencion-l1 conteo:" in capsys.readouterr().out
    session.refresh(mensaje)
    assert mensaje.body_text == "texto que main puede purgar"
    session.commit()
    assert main(["--apply"]) == 0
    assert "retencion-l1 aplicado:" in capsys.readouterr().out
    session.refresh(mensaje)
    assert mensaje.body_text == ""


@pytest.mark.parametrize("estado", _CLIENTES)
def test_revision_pausada_desde_un_cliente_no_se_purga(session: Session, estado: str) -> None:
    lead = _lead(
        session,
        status="revision",
        paused_from=estado,
        business=f"Pausa {estado}",
        contact_email=f"pausa-{estado}@estudio.cl",
        place_id=f"place-l1-pausa-{estado}",
    )
    cuerpo = "texto de hace 200 días"
    html = f"<p>{cuerpo}</p>"
    mensaje = _mensaje(session, lead, cuando=AHORA - timedelta(days=200), cuerpo=cuerpo)
    assert aplicar(session, AHORA, apply=True) == 0
    assert mensaje.body_text == cuerpo
    assert mensaje.body_html == html


@pytest.mark.parametrize("estado", _CLIENTES)
def test_lead_en_estado_cliente_no_se_purga(session: Session, estado: str) -> None:
    lead = _lead(
        session,
        status=estado,
        business=f"Cliente {estado}",
        contact_email=f"directo-{estado}@estudio.cl",
        place_id=f"place-l1-directo-{estado}",
    )
    cuerpo = "texto de hace 200 días"
    html = f"<p>{cuerpo}</p>"
    mensaje = _mensaje(session, lead, cuando=AHORA - timedelta(days=200), cuerpo=cuerpo)
    assert aplicar(session, AHORA, apply=True) == 0
    assert mensaje.body_text == cuerpo
    assert mensaje.body_html == html

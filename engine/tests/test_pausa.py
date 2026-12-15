"""Pausa preventiva, dedupe y ack. La pausa no es una baja."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from core.config import reset_settings
from core.pausa import abrir, levantar, vencer
from core.suppression import is_suppressed
from db.models import Lead, Message, SendPause, Suppression
from db.repositories import LeadRepository, MessageRepository
from db.session import create_all, reset_engine, session_scope
from worker.clock import FakeClock
from worker.defaults import build_default_ports
from worker.ports import InboundMail, JobContext
from worker.sending import apply_inbound

_AHORA = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)  # lunes
_SANTIAGO = ZoneInfo("America/Santiago")
_VENCE = date(2026, 3, 10)


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> object:
    url = f"sqlite:///{(tmp_path / 'pausa.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings()
    reset_engine()
    create_all()
    with session_scope() as current:
        yield current
    reset_engine()
    reset_settings()


def _lead(session: Session, email: str, place: str, business: str) -> Lead:
    return LeadRepository(session).add(
        Lead(
            source="outbound_demo",
            business=business,
            category="estudio",
            city="Santiago",
            commune="Providencia",
            opportunity_score=10,
            status="enviado",
            estimated_value_clp=100_000,
            high_value=False,
            tone="tu",
            contact_email=email,
            place_id=place,
        )
    )


def _ctx(session: Session) -> JobContext:
    return JobContext(
        session=session,
        clock=FakeClock(_AHORA),
        rng=__import__("random").Random(1),
        ports=build_default_ports(),
    )


def test_pausa_inmediata_bloquea_el_envio(session: Session) -> None:
    lead = _lead(session, "pausa@estudio.cl", "place-pausa", "Pausa Estudio")
    ctx = _ctx(session)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="pausa@estudio.cl",
                body="",
                intent="otro",
                ilegible=True,
                raw="bytes-que-no-se-leen",
                uid="9",
            )
        ],
    )
    assert is_suppressed(session, lead) is True
    assert session.scalars(select(Suppression)).all() == []
    guardada = session.scalar(select(SendPause))
    assert guardada is not None
    assert guardada.raw_text == "bytes-que-no-se-leen"
    assert guardada.status == "abierta"


@pytest.mark.parametrize(
    "inicio",
    [
        datetime(2026, 3, 6, 12, 0, tzinfo=_SANTIAGO),
        datetime(2026, 3, 7, 12, 0, tzinfo=_SANTIAGO),
        datetime(2026, 3, 8, 12, 0, tzinfo=_SANTIAGO),
    ],
)
def test_la_pausa_vence_a_los_dos_dias_habiles(session: Session, inicio: datetime) -> None:
    lead = _lead(session, "vence@estudio.cl", "place-vence", "Vence Estudio")
    lead.website_url = "https://vence-estudio.cl"
    abierta = abrir(
        session,
        email="vence@estudio.cl",
        place_id="place-vence",
        raw="no se leyó",
        now=inicio,
        lead_id=lead.id,
    )
    assert abierta.due_at.astimezone(_SANTIAGO).date() == _VENCE
    assert vencer(session, inicio) == 0
    assert session.scalars(select(Suppression)).all() == []
    hechas = vencer(session, datetime(2026, 3, 10, 12, 0, tzinfo=_SANTIAGO))
    assert hechas == 1
    assert abierta.status == "baja"
    baja = session.scalar(select(Suppression).where(Suppression.kind == "email"))
    assert baja is not None
    assert baja.origen == "worker"
    assert baja.reason == "vencimiento_revision"
    assert abierta.raw_text == ""
    assert abierta.excerpt
    dominio = session.scalar(select(Suppression).where(Suppression.kind == "domain"))
    assert dominio is not None
    assert dominio.origen == "worker"
    assert dominio.reason == "vencimiento_revision"
    assert is_suppressed(session, lead) is True


def test_levantar_la_pausa_exige_nota(session: Session) -> None:
    lead = _lead(session, "nota@estudio.cl", "place-nota", "Nota Estudio")
    fila = abrir(
        session,
        email="nota@estudio.cl",
        place_id="place-nota",
        raw="ruido",
        now=_AHORA,
    )
    with pytest.raises(ValueError, match="nota"):
        levantar(session, fila.id, "  ", actor="owner@example.com", now=_AHORA)
    assert is_suppressed(session, lead) is True
    levantar(session, fila.id, "no pide la baja", actor="owner@example.com", now=_AHORA)
    assert fila.status == "levantada"
    assert is_suppressed(session, lead) is False


def test_duplicado_suma_contador_sin_sobrescribir(session: Session) -> None:
    lead = _lead(session, "dup@estudio.cl", "place-dup", "Dup Estudio")
    ctx = _ctx(session)
    correo = InboundMail(
        from_email="dup@estudio.cl",
        body="texto original",
        intent="interesado",
        message_id="<dup@estudio.cl>",
        subject="Hola",
        sent_on="Mon, 2 Mar 2026 10:00:00 -0300",
    )
    assert apply_inbound(ctx, [correo]) == 1
    segundo = InboundMail(
        from_email="dup@estudio.cl",
        body="texto pisado",
        intent="otro",
        message_id="<dup@estudio.cl>",
        subject="Hola",
        sent_on="Mon, 2 Mar 2026 10:00:00 -0300",
    )
    assert apply_inbound(ctx, [segundo]) == 0
    filas = [
        row for row in MessageRepository(session).list(lead_id=lead.id) if row.direction == "in"
    ]
    assert len(filas) == 1
    assert filas[0].body_text == "texto original"
    assert filas[0].check_result["count"] == 2
    assert filas[0].check_result["last_at"]


def test_sin_message_id_el_hash_separa_cuerpos(session: Session) -> None:
    lead = _lead(session, "hash@estudio.cl", "place-hash", "Hash Estudio")
    ctx = _ctx(session)
    base = dict(from_email="hash@estudio.cl", intent="interesado", subject="Aviso", sent_on="hoy")
    assert apply_inbound(ctx, [InboundMail(body="uno", **base)]) == 1
    assert apply_inbound(ctx, [InboundMail(body="uno", **base)]) == 0
    assert apply_inbound(ctx, [InboundMail(body="dos", **base)]) == 1
    filas = [
        row for row in MessageRepository(session).list(lead_id=lead.id) if row.direction == "in"
    ]
    assert len(filas) == 2
    original = next(row for row in filas if row.body_text == "uno")
    assert original.check_result["count"] == 2


def test_el_mismo_message_id_llega_a_cada_lead(session: Session) -> None:
    uno = _lead(session, "mismo@estudio.cl", "place-mismo-1", "Mismo Uno")
    dos = _lead(session, "mismo@estudio.cl", "place-mismo-2", "Mismo Dos")
    ctx = _ctx(session)
    assert (
        apply_inbound(
            ctx,
            [
                InboundMail(
                    from_email="mismo@estudio.cl",
                    body="por favor baja",
                    intent="opt_out",
                    message_id="<igual@estudio.cl>",
                )
            ],
        )
        == 1
    )
    assert is_suppressed(session, uno) is True
    assert is_suppressed(session, dos) is True
    for lead in (uno, dos):
        entrantes = [
            row for row in MessageRepository(session).list(lead_id=lead.id) if row.direction == "in"
        ]
        assert len(entrantes) == 1


def test_el_vencimiento_es_un_job_propio() -> None:
    from worker.jobs import JOBS
    from worker.scheduler import build_scheduler

    assert "pause_expiry" in JOBS
    agenda = build_scheduler("test")
    assert agenda.get_job("pause_expiry") is not None


def test_error_de_base_no_se_marca_leido(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _lead(session, "lock@estudio.cl", "place-lock", "Lock Estudio")
    excluidos: list[str] = []

    class _Puerto:
        def excluir_ack(self, uid: str) -> None:
            excluidos.append(uid)

    ctx = _ctx(session)
    ctx.ports.inbound = _Puerto()  # type: ignore[assignment]

    def rompe(*_args: object, **_kwargs: object) -> bool:
        raise OperationalError("lock timeout", {}, Exception("lock"))

    monkeypatch.setattr("worker.sending._aplicar_correo", rompe)
    apply_inbound(
        ctx,
        [InboundMail(from_email="lock@estudio.cl", body="baja", intent="opt_out", uid="15")],
    )
    assert excluidos == ["15"]
    assert session.scalars(select(SendPause)).all() == []
    assert session.scalars(select(Message).where(Message.direction == "in")).all() == []


def test_vencimiento_no_cierra_un_dominio_compartido(session: Session) -> None:
    lead = _lead(session, "vence@gmail.com", "place-gmail", "Vence Gmail")
    fila = abrir(
        session,
        email="vence@gmail.com",
        place_id="place-gmail",
        raw="baja",
        now=_AHORA,
        lead_id=lead.id,
    )
    fila.due_at = _AHORA
    assert vencer(session, _AHORA) == 1
    assert session.scalar(select(Suppression).where(Suppression.kind == "domain")) is None
    correo = session.scalar(select(Suppression).where(Suppression.kind == "email"))
    assert correo is not None and correo.reason == "vencimiento_revision"
    assert correo.origen == "worker"
    from api.errors import ApiError
    from api.services import correct_suppression

    with pytest.raises(ApiError, match="solo se corrige un alta interna de la api"):
        correct_suppression(
            session,
            correo.id,
            actor_email="owner@example.com",
            evidence="el operador se equivocó",
            motive="error_operador",
        )


def test_sin_lead_el_vencimiento_no_crea_baja(session: Session) -> None:
    fila = abrir(session, email="", place_id="", raw="ruido", now=_AHORA)
    fila.due_at = _AHORA
    assert vencer(session, _AHORA) == 0
    assert session.scalars(select(Suppression)).all() == []
    assert fila.status == "abierta"


def test_respuesta_previa_encuentra_el_lead(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    lead = _lead(session, "respuesta@estudio.cl", "place-respuesta", "Respuesta")
    session.add(
        Message(
            lead_id=lead.id,
            thread_id=lead.id,
            direction="out",
            channel="email_outreach",
            status="sent",
            body_text="hola",
            provider_message_id="<sale@estudio.cl>",
        )
    )
    session.flush()
    caplog.set_level(logging.ERROR, logger="worker")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="",
                body="",
                intent="otro",
                ilegible=True,
                raw="linea rota",
                uid="4",
                in_reply_to="<sale@estudio.cl>",
            )
        ],
    )
    assert is_suppressed(session, lead) is True
    assert "sin remitente" not in caplog.text


def test_sin_remitente_queda_en_revision_sin_pausa(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    lead = _lead(session, "otro@estudio.cl", "place-otro", "Otro")
    caplog.set_level(logging.ERROR, logger="worker")
    apply_inbound(
        _ctx(session),
        [InboundMail(from_email="", body="", intent="otro", ilegible=True, raw="binario", uid="8")],
    )
    pausa = session.scalar(select(SendPause))
    assert pausa is not None
    assert pausa.email_hash is None
    assert pausa.lead_id is None
    assert pausa.raw_text == "binario"
    assert is_suppressed(session, lead) is False
    assert "sin remitente" in caplog.text
    pausa.due_at = _AHORA
    assert vencer(session, _AHORA) == 0


def test_el_crudo_se_borra_al_resolver_y_a_los_90_dias(session: Session) -> None:
    from datetime import timedelta

    from core.suppression import erase_personal_data
    from worker.retention_l1 import aplicar

    lead = _lead(session, "crudo@estudio.cl", "place-crudo", "Crudo")
    fila = abrir(
        session,
        email="crudo@estudio.cl",
        place_id="place-crudo",
        raw="texto largo de la revisión",
        now=_AHORA,
        lead_id=lead.id,
    )
    levantar(session, fila.id, "no es baja", actor="owner@example.com", now=_AHORA)
    assert fila.raw_text == ""
    assert fila.actor_email == "owner@example.com"
    otra = abrir(
        session,
        email="crudo@estudio.cl",
        place_id="place-crudo",
        raw="pidió la baja",
        now=_AHORA,
        lead_id=lead.id,
    )
    otra.due_at = _AHORA
    vencer(session, _AHORA)
    assert otra.raw_text == ""
    assert otra.excerpt
    hace = _AHORA - timedelta(days=91)
    vieja = abrir(session, email="", place_id="", raw="todavia crudo", now=hace)
    assert aplicar(session, _AHORA, apply=True) >= 1
    assert vieja.raw_text == ""
    assert session.get(SendPause, vieja.id) is not None
    reciente = abrir(
        session,
        email="borra@estudio.cl",
        place_id="place-borra",
        raw="secreto",
        now=_AHORA,
    )
    quien = _lead(session, "borra@estudio.cl", "place-borra", "Borra")
    erase_personal_data(session, quien)
    assert reciente.raw_text == ""

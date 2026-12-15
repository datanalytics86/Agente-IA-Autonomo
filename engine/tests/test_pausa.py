"""Pausa preventiva, dedupe y ack. La pausa no es una baja."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from core.config import reset_settings
from core.pausa import abrir, levantar, vencer
from core.suppression import is_suppressed
from db.models import Lead, Message, PauseKey, SendPause, Suppression
from db.repositories import LeadRepository, MessageRepository
from db.session import create_all, reset_engine, session_scope
from worker.clock import FakeClock
from worker.defaults import build_default_ports
from worker.ports import InboundMail, JobContext
from worker.sending import apply_inbound

_AHORA = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)  # lunes
_SANTIAGO = ZoneInfo("America/Santiago")
_VENCE = date(2026, 3, 10)


def _base_pg(externa: str) -> tuple[str, str]:
    nombre = "pausa_" + uuid4().hex[:12]
    admin = externa.rsplit("/", 1)[0] + "/postgres"
    motor = create_engine(admin, isolation_level="AUTOCOMMIT")
    with motor.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{nombre}"'))
    motor.dispose()
    return nombre, externa.rsplit("/", 1)[0] + "/" + nombre


def _borrar_pg(externa: str, nombre: str) -> None:
    admin = externa.rsplit("/", 1)[0] + "/postgres"
    motor = create_engine(admin, isolation_level="AUTOCOMMIT")
    with motor.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{nombre}" WITH (FORCE)'))
    motor.dispose()


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> object:
    externa = os.environ.get("TEST_DATABASE_URL", "")
    nombre = ""
    if externa.startswith("postgres"):
        nombre, url = _base_pg(externa)
    else:
        url = f"sqlite:///{(tmp_path / 'pausa.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings()
    reset_engine()
    create_all()
    try:
        with session_scope() as current:
            yield current
    finally:
        reset_engine()
        reset_settings()
        if nombre:
            _borrar_pg(externa, nombre)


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
    reciente.excerpt = "extracto"
    reciente.note = "nota privada"
    correo = reciente.email_hash
    apertura = reciente.opened_at
    erase_personal_data(session, quien)
    assert reciente.raw_text == ""
    assert reciente.excerpt == ""
    assert reciente.note == ""
    assert reciente.status == "baja"
    assert reciente.email_hash == correo
    assert reciente.opened_at == apertura
    assert is_suppressed(session, quien) is True


def _saliente(session: Session, lead: Lead, message_id: str) -> None:
    session.add(
        Message(
            lead_id=lead.id,
            thread_id=lead.id,
            direction="out",
            channel="email_outreach",
            status="sent",
            body_text="hola",
            provider_message_id=message_id,
        )
    )
    session.flush()


def _ficha(email: str) -> object:
    return type("Ficha", (), {"contact_email": email, "place_id": ""})()


def test_baja_desde_otro_correo_del_hilo(session: Session) -> None:
    from db.normalize import contact_hash

    lead = _lead(session, "contacto@estudio-b12.cl", "place-b12", "Estudio B12")
    lead.website_url = "https://estudio-b12.cl"
    _saliente(session, lead, "<Sale@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="otro@gmail.com",
                body="por favor baja",
                intent="otro",
                in_reply_to="sale@estudio.cl",
            )
        ],
    )
    vecino = _lead(session, "vecino@estudio-b12.cl", "place-vecino-b12", "Vecino B12")
    assert is_suppressed(session, lead) is True
    assert is_suppressed(session, vecino) is True
    assert is_suppressed(session, _ficha("otro@gmail.com")) is True
    assert is_suppressed(session, _ficha("ajeno@gmail.com")) is False
    assert session.scalars(select(Suppression)).all() == []
    for fila in session.scalars(select(SendPause)).all():
        fila.due_at = _AHORA
    assert vencer(session, _AHORA) == 2
    ajeno = contact_hash("email", "otro@gmail.com")
    correo = session.scalar(select(Suppression).where(Suppression.value_hash == ajeno))
    assert correo is not None and correo.origen == "worker" and correo.kind == "email"
    assert correo.reason == "vencimiento_revision"
    dominio = session.scalar(select(Suppression).where(Suppression.kind == "domain"))
    assert dominio is not None
    assert dominio.value_hash == contact_hash("domain", "estudio-b12.cl")
    assert dominio.reason == "vencimiento_revision"
    assert (
        session.scalar(
            select(Suppression).where(
                Suppression.kind == "domain",
                Suppression.value_hash == contact_hash("domain", "gmail.com"),
            )
        )
        is None
    )


def test_references_de_otro_caso_tambien_cierra(session: Session) -> None:
    lead = _lead(session, "contacto@estudio-ref.cl", "place-ref", "Estudio Ref")
    _saliente(session, lead, "<Sale@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="otro@gmail.com",
                body="por favor baja",
                intent="otro",
                references=" <noise@x> <SALE@estudio.cl> ",
            )
        ],
    )
    assert is_suppressed(session, lead) is True
    assert is_suppressed(session, _ficha("otro@gmail.com")) is True
    assert session.scalars(select(Suppression)).all() == []
    for fila in session.scalars(select(SendPause)).all():
        fila.due_at = _AHORA
    assert vencer(session, _AHORA) == 2
    assert is_suppressed(session, lead) is True


def test_ambigua_pausa_el_lead_y_la_direccion_nueva(session: Session) -> None:
    lead = _lead(session, "contacto@estudio-amb.cl", "place-amb", "Estudio Amb")
    _saliente(session, lead, "<sale@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="otro@gmail.com",
                body="ok, lo veo",
                intent="otro",
                in_reply_to="<sale@estudio.cl>",
            )
        ],
    )
    assert session.scalars(select(Suppression)).all() == []
    assert is_suppressed(session, lead) is True
    assert is_suppressed(session, _ficha("otro@gmail.com")) is True
    pausas = list(session.scalars(select(SendPause)))
    assert len(pausas) == 2
    assert all(fila.lead_id == lead.id and fila.status == "abierta" for fila in pausas)
    assert any(fila.place_hash for fila in pausas)
    assert any(fila.place_hash is None for fila in pausas)


def test_sin_calce_queda_en_revision(session: Session) -> None:
    lead = _lead(session, "contacto@estudio-no.cl", "place-no", "Estudio No")
    _saliente(session, lead, "<sale@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="otro@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<no-es-nuestro@x>",
            )
        ],
    )
    assert is_suppressed(session, lead) is False
    assert session.scalars(select(Suppression)).all() == []
    pausa = session.scalar(select(SendPause))
    assert pausa is not None
    assert pausa.lead_id is None
    assert pausa.status == "abierta"
    assert pausa.due_at.astimezone(_SANTIAGO).date() == date(2026, 3, 4)
    pausa.due_at = _AHORA
    assert vencer(session, _AHORA) == 1
    assert pausa.status == "baja"
    assert is_suppressed(session, lead) is False
    assert is_suppressed(session, _ficha("otro@gmail.com")) is True
    correo = session.scalar(select(Suppression).where(Suppression.kind == "email"))
    assert correo is not None
    assert correo.reason == "vencimiento_revision"
    assert correo.origen == "worker"


@pytest.mark.parametrize(
    "ajeno",
    ["<unico-saleX@estudio.cl>", "<unico-sale@otro.cl>", "<uni@estudio.cl>"],
)
def test_un_message_id_parecido_no_calza(session: Session, ajeno: str) -> None:
    marca = ajeno.strip("<>").split("@", 1)[0]
    lead = _lead(session, f"{marca}@estudio-id.cl", f"place-{marca}", f"Estudio {marca}")
    _saliente(session, lead, "<unico-sale@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="otro@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to=ajeno,
            )
        ],
    )
    assert is_suppressed(session, lead) is False
    assert session.scalars(select(Suppression)).all() == []
    pausa = session.scalar(select(SendPause))
    assert pausa is not None
    assert pausa.lead_id is None
    assert pausa.status == "abierta"


def test_from_de_cabecera_no_entra_al_reenvio(session: Session) -> None:
    tercero = _lead(session, "tercero@otro.cl", "place-tercero", "Tercero")
    crudo = (
        "From: \r\nTo: inbox@example.com\r\nMIME-Version: 1.0\r\n"
        "Content-Type: multipart/mixed; boundary=abc\r\n\r\n"
        "--abc\r\nContent-Type: text/plain\r\n\r\ngracias\r\n"
        "--abc\r\nContent-Type: message/rfc822\r\n\r\n"
        "From: Tercero <tercero@otro.cl>\r\nSubject: baja\r\n\r\n"
        "por favor baja\r\n--abc--\r\n"
    )
    apply_inbound(
        _ctx(session),
        [InboundMail(from_email="", body="gracias", intent="otro", raw=crudo, uid="3")],
    )
    assert is_suppressed(session, tercero) is False
    pausa = session.scalar(select(SendPause))
    assert pausa is not None and pausa.email_hash is None


def test_linea_corrupta_pasa_el_crudo_y_queda_en_revision(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from integrations.email.inbound import parse_rfc822
    from worker.defaults import _InboundBridge

    carla = _lead(session, "carla@estudio.cl", "place-carla", "Carla")
    parsed = parse_rfc822(
        b"XXX corrupto\r\nFrom: Carla <carla@estudio.cl>\r\nSubject: re\r\n\r\npor favor baja\r\n"
    )
    assert "@" not in parsed.from_addr
    assert "From: Carla" in parsed.raw_text

    class _Poller:
        def poll(self) -> list[object]:
            return [parsed]

    mails = _InboundBridge(_Poller()).poll()
    assert len(mails) == 1
    assert "From: Carla" in mails[0].raw
    caplog.set_level(logging.ERROR, logger="worker")
    apply_inbound(_ctx(session), mails)
    assert is_suppressed(session, carla) is False
    pausa = session.scalar(select(SendPause))
    assert pausa is not None and pausa.email_hash is None and pausa.lead_id is None
    assert "sin remitente" in caplog.text


def test_puente_no_descarta_un_remitente_sin_arroba(session: Session) -> None:
    from integrations.email.base import InboundMail as Parsed
    from worker.defaults import _InboundBridge

    carla = _lead(session, "carla-puente@estudio.cl", "place-puente", "Carla Puente")
    crudo = "From: Carla <carla-puente@estudio.cl>\r\nSubject: re\r\n\r\npor favor baja\r\n"

    class _Poller:
        def poll(self) -> list[Parsed]:
            return [
                Parsed(
                    message_id="<in@x>",
                    from_addr="binario",
                    to_addr="inbox@example.com",
                    subject="re",
                    text="por favor baja",
                    uid="15",
                    raw_text=crudo,
                )
            ]

    mails = _InboundBridge(_Poller()).poll()
    assert len(mails) == 1
    assert mails[0].from_email == ""
    assert "carla-puente@estudio.cl" in mails[0].raw
    apply_inbound(_ctx(session), mails)
    assert is_suppressed(session, carla) is True
    assert session.scalar(select(Suppression).where(Suppression.kind == "email")) is not None


def test_una_pausa_mala_no_frena_el_vencimiento(
    session: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Un INSERT inválido en una pausa no revierte a la otra. El fallo queda en el log."""
    import logging

    from sqlalchemy.exc import InternalError, PendingRollbackError

    from core import pausa as pausa_mod
    from worker.sending import job_pause_expiry

    buena = _lead(session, "buena@estudio.cl", "place-buena", "Buena")
    mala_lead = _lead(session, "mala@estudio.cl", "place-mala", "Mala")
    fila = abrir(
        session,
        email="buena@estudio.cl",
        place_id="place-buena",
        raw="baja",
        now=_AHORA,
        lead_id=buena.id,
    )
    fila.due_at = _AHORA
    mala = abrir(
        session,
        email="mala@estudio.cl",
        place_id="place-mala",
        raw="baja",
        now=_AHORA,
        lead_id=mala_lead.id,
    )
    mala.due_at = _AHORA
    real = pausa_mod._a_baja

    def _a_baja(sesion: Session, row: SendPause, lead_id: str) -> None:
        if lead_id == mala_lead.id:
            sesion.execute(
                text(
                    "INSERT INTO suppression (id, kind, value_hash, reason, source) "
                    "VALUES ('roto', NULL, 'hash-roto', 'baja', 'revision')"
                )
            )
            return
        real(sesion, row, lead_id)

    monkeypatch.setattr(pausa_mod, "_a_baja", _a_baja)
    caplog.set_level(logging.ERROR, logger="worker")
    buena_id, mala_id = fila.id, mala.id
    session.commit()
    job_pause_expiry(_ctx(session))

    def estados() -> tuple[str, str]:
        stmt = select(SendPause.id, SendPause.status).where(SendPause.id.in_([buena_id, mala_id]))
        filas = dict(session.execute(stmt).all())
        return filas[buena_id], filas[mala_id]

    try:
        session.expire_all()
        buena_status, mala_status = estados()
    except (PendingRollbackError, InternalError):
        session.rollback()
        buena_status, mala_status = estados()
    assert buena_status == "baja"
    assert mala_status == "abierta"
    assert "vencer pausa" in caplog.text
    assert "IntegrityError" in caplog.text


def test_el_fixture_usa_postgres_si_esta_definido(session: Session) -> None:
    if not os.environ.get("TEST_DATABASE_URL", "").startswith("postgres"):
        pytest.skip("sin TEST_DATABASE_URL")
    assert session.get_bind().dialect.name == "postgresql"


def test_borrar_al_titular_vacia_la_pausa_de_la_direccion_nueva(session: Session) -> None:
    from core.suppression import erase_personal_data

    lead = _lead(session, "contacto@estudio-erase.cl", "place-erase", "Erase")
    _saliente(session, lead, "<sale-erase@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-erase@estudio.cl>",
                message_id="<in-erase@x>",
            )
        ],
    )
    ajena = next(fila for fila in session.scalars(select(SendPause)) if fila.place_hash is None)
    ajena.excerpt = "extracto ajeno"
    ajena.note = "nota ajena"
    assert ajena.lead_id == lead.id
    assert ajena.raw_text
    erase_personal_data(session, lead)
    assert ajena.raw_text == ""
    assert ajena.excerpt == ""
    assert ajena.note == ""
    assert ajena.status == "baja"
    assert ajena.lead_id == lead.id


def test_reentrega_suma_y_no_abre_otra_pausa(session: Session) -> None:
    lead = _lead(session, "contacto@estudio-dup.cl", "place-dup-b13", "Dup B13")
    _saliente(session, lead, "<sale-dup@estudio.cl>")
    correo = InboundMail(
        from_email="nuevo@gmail.com",
        body="por favor baja",
        intent="opt_out",
        in_reply_to="<sale-dup@estudio.cl>",
        message_id="<mismo@x>",
        subject="Re",
        sent_on="lun",
    )
    ctx = _ctx(session)
    assert apply_inbound(ctx, [correo]) == 1
    assert apply_inbound(ctx, [correo]) == 1
    pausas = list(session.scalars(select(SendPause)))
    assert len(pausas) == 2
    assert {fila.count for fila in pausas} == {2}
    entrantes = [
        row for row in MessageRepository(session).list(lead_id=lead.id) if row.direction == "in"
    ]
    assert len(entrantes) == 1
    assert entrantes[0].check_result["count"] == 2


def test_in_reply_to_gana_sobre_references(session: Session) -> None:
    uno = _lead(session, "uno@alfa-hilo.cl", "place-hilo-1", "Hilo Uno")
    dos = _lead(session, "dos@beta-hilo.cl", "place-hilo-2", "Hilo Dos")
    _saliente(session, uno, "<sale-uno@estudio.cl>")
    _saliente(session, dos, "<sale-dos@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-uno@estudio.cl>",
                references="<sale-uno@estudio.cl> <sale-dos@estudio.cl>",
                message_id="<prio@x>",
            )
        ],
    )
    assert is_suppressed(session, uno) is True
    assert is_suppressed(session, dos) is False


def test_references_ambiguo_pausa_y_vence_a_todos(session: Session) -> None:
    uno = _lead(session, "uno-ref@alfa-href.cl", "place-href-1", "Href Uno")
    dos = _lead(session, "dos-ref@beta-href.cl", "place-href-2", "Href Dos")
    _saliente(session, uno, "<sale-a@estudio.cl>")
    _saliente(session, dos, "<sale-b@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                references="<sale-a@estudio.cl> <sale-b@estudio.cl>",
                message_id="<ambos@x>",
            )
        ],
    )
    assert session.scalars(select(Suppression)).all() == []
    assert is_suppressed(session, uno) is True
    assert is_suppressed(session, dos) is True
    for fila in session.scalars(select(SendPause)).all():
        fila.due_at = _AHORA
    assert vencer(session, _AHORA) >= 2
    assert is_suppressed(session, uno) is True
    assert is_suppressed(session, dos) is True
    assert session.scalars(select(Suppression)).all()


def test_baja_sin_lead_por_el_endpoint(session: Session) -> None:
    from core.pausa import convertir

    lead = _lead(session, "contacto@estudio-b22.cl", "place-b22", "B22")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="suelto@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<no-existe@x>",
            )
        ],
    )
    pausa = session.scalar(select(SendPause))
    assert pausa is not None and pausa.lead_id is None
    convertir(session, pausa.id, actor="owner@example.com")
    assert pausa.status == "baja"
    assert pausa.actor_email == "owner@example.com"
    assert is_suppressed(session, lead) is False
    assert is_suppressed(session, _ficha("suelto@gmail.com")) is True


def test_direccion_propia_no_pausa_ni_guarda_el_cuerpo(
    session: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from core.config import get_settings

    lead = _lead(session, "contacto@estudio-propio.cl", "place-propio", "Propio")
    _saliente(session, lead, "<sale-propio@estudio.cl>")
    ajustes = get_settings()
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <out@estudio-propio.cl>")
    monkeypatch.setattr(ajustes, "outreach_imap_user", "buzon@estudio-propio.cl")
    caplog.set_level(logging.ERROR, logger="worker")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="colega@estudio-propio.cl",
                body="por favor baja SECRETO-PROPIO",
                intent="opt_out",
                in_reply_to="<sale-propio@estudio.cl>",
                message_id="<propio@estudio-propio.cl>",
                uid="77",
            )
        ],
    )
    assert is_suppressed(session, lead) is False
    assert session.scalars(select(Suppression)).all() == []
    pausa = session.scalar(select(SendPause))
    assert pausa is not None
    assert pausa.status == "cerrado_interno"
    assert pausa.email_hash is None
    assert pausa.place_hash is None
    assert pausa.lead_id is None
    assert pausa.raw_text == ""
    assert pausa.note == "interno"
    assert pausa.excerpt == "<propio@estudio-propio.cl>"
    assert pausa.actor_email == "colega@estudio-propio.cl"
    assert "SECRETO-PROPIO" not in caplog.text
    assert "SECRETO-PROPIO" not in (pausa.raw_text or "")
    assert "SECRETO-PROPIO" not in (pausa.note or "")
    assert "SECRETO-PROPIO" not in (pausa.excerpt or "")
    assert "direccion propia" in caplog.text
    pausa.due_at = _AHORA
    assert vencer(session, _AHORA) == 0
    assert pausa.status == "cerrado_interno"
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="colega@estudio-propio.cl",
                body="otro secreto",
                intent="opt_out",
                message_id="<propio@estudio-propio.cl>",
                uid="78",
            )
        ],
    )
    assert len(session.scalars(select(SendPause)).all()) == 1
    assert pausa.count == 2


@pytest.mark.parametrize(
    "falla",
    [RuntimeError("disco"), OperationalError("lock", {}, Exception("x"))],
)
def test_direccion_propia_sin_registro_no_se_marca(
    session: Session, monkeypatch: pytest.MonkeyPatch, falla: Exception
) -> None:
    from core.config import get_settings

    _lead(session, "contacto@estudio-ack.cl", "place-ack", "Ack")
    ajustes = get_settings()
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <out@estudio-ack.cl>")
    excluidos: list[str] = []

    class _Puerto:
        def excluir_ack(self, uid: str) -> None:
            excluidos.append(uid)

    ctx = _ctx(session)
    ctx.ports.inbound = _Puerto()  # type: ignore[assignment]

    def rompe(*_args: object, **_kwargs: object) -> object:
        raise falla

    monkeypatch.setattr("worker.sending._registro_propio", rompe)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="out@estudio-ack.cl",
                body="por favor baja",
                intent="opt_out",
                uid="88",
            )
        ],
    )
    assert excluidos == ["88"]
    assert session.scalars(select(SendPause)).all() == []


def test_el_grupo_se_levanta_junto_y_tambien_por_separado(session: Session) -> None:
    from core.pausa import convertir, levantar

    lead = _lead(session, "contacto@estudio-grupo.cl", "place-grupo", "Grupo")
    lead.website_url = "https://estudio-grupo.cl"
    _saliente(session, lead, "<sale-grupo@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-grupo@estudio.cl>",
                message_id="<grupo@x>",
            )
        ],
    )
    pausas = list(session.scalars(select(SendPause)))
    assert len(pausas) == 2
    assert pausas[0].group_id and pausas[0].group_id == pausas[1].group_id
    lead_pausa = next(fila for fila in pausas if fila.place_hash)
    ajena = next(fila for fila in pausas if fila.place_hash is None)
    levantar(
        session,
        lead_pausa.id,
        "no es baja",
        actor="owner@example.com",
        grupo=True,
        now=_AHORA,
    )
    assert lead_pausa.status == "levantada"
    assert ajena.status == "levantada"
    assert lead_pausa.note == "no es baja"
    assert ajena.note == "no es baja"
    assert lead_pausa.actor_email == "owner@example.com"
    assert ajena.actor_email == "owner@example.com"
    assert session.scalars(select(Suppression)).all() == []

    otra = _lead(session, "contacto@estudio-sep.cl", "place-sep", "Sep")
    otra.website_url = "https://estudio-sep.cl"
    _saliente(session, otra, "<sale-sep@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="otro-sep@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-sep@estudio.cl>",
                message_id="<sep@x>",
            )
        ],
    )
    par = [fila for fila in session.scalars(select(SendPause)) if fila.lead_id == otra.id]
    assert len(par) == 2
    del_lead = next(fila for fila in par if fila.place_hash)
    del_ajena = next(fila for fila in par if fila.place_hash is None)
    levantar(session, del_ajena.id, "esta no", actor="owner@example.com", now=_AHORA)
    convertir(session, del_lead.id, actor="owner@example.com")
    assert del_ajena.status == "levantada"
    assert del_lead.status == "baja"
    assert is_suppressed(session, otra) is True
    dominio = session.scalar(
        select(Suppression).where(
            Suppression.kind == "domain",
            Suppression.reason == "vencimiento_revision",
        )
    )
    assert dominio is not None


def test_reentrega_tras_levantar_no_abre_pausa(session: Session) -> None:
    from core.pausa import levantar

    lead = _lead(session, "contacto@estudio-re.cl", "place-re", "Re")
    _saliente(session, lead, "<sale-re@estudio.cl>")
    primero = InboundMail(
        from_email="nuevo@gmail.com",
        body="por favor baja",
        intent="opt_out",
        in_reply_to="<sale-re@estudio.cl>",
        message_id="<mismo-re@x>",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [primero])
    for fila in session.scalars(select(SendPause)).all():
        levantar(session, fila.id, "revisada", actor="owner@example.com", now=_AHORA)
    apply_inbound(ctx, [primero])
    assert {fila.status for fila in session.scalars(select(SendPause))} == {"levantada"}
    entrantes = [
        row for row in MessageRepository(session).list(lead_id=lead.id) if row.direction == "in"
    ]
    assert len(entrantes) == 1
    assert entrantes[0].check_result["count"] == 2
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-re@estudio.cl>",
                message_id="<nuevo-re@x>",
            )
        ],
    )
    abiertas = [fila for fila in session.scalars(select(SendPause)) if fila.status == "abierta"]
    assert len(abiertas) == 2


def _baja(session: Session, kind: str, valor: str) -> Suppression | None:
    from db.normalize import contact_hash

    digest = contact_hash(kind, valor)
    return session.scalar(
        select(Suppression).where(
            Suppression.kind == kind,
            Suppression.value_hash == digest,
        )
    )


def test_erase_con_pausa_abierta_es_borrar_datos(session: Session) -> None:
    from api.errors import ApiError
    from api.services import correct_suppression
    from core.suppression import erase_personal_data

    lead = _lead(session, "contacto@estudio-borra.cl", "place-borra-datos", "Borra Datos")
    lead.website_url = "https://estudio-borra.cl"
    _saliente(session, lead, "<sale-borra@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-borra@estudio.cl>",
                message_id="<borra@x>",
            )
        ],
    )
    claves = [fila.key_hash for fila in session.scalars(select(PauseKey))]
    assert claves
    erase_personal_data(session, lead)
    assert [fila.key_hash for fila in session.scalars(select(PauseKey))] == claves
    assert lead.contact_email is None
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []
    correo = _baja(session, "email", "contacto@estudio-borra.cl")
    lugar = _baja(session, "lead", "place-borra-datos")
    dominio = _baja(session, "domain", "estudio-borra.cl")
    assert correo is not None and correo.reason == "borrar_datos" and correo.origen == "worker"
    assert lugar is not None and lugar.reason == "borrar_datos", "falta el place_id"
    assert dominio is not None and dominio.reason == "borrar_datos", "falta el dominio"
    ajena = _baja(session, "email", "nuevo@gmail.com")
    assert ajena is not None and ajena.reason == "borrar_datos", "falta la direccion nueva"
    for fila in session.scalars(select(Suppression)):
        assert fila.reason == "borrar_datos" and fila.origen == "worker", (
            fila.kind,
            fila.reason,
            fila.origen,
        )
    with pytest.raises(ApiError, match="solo se corrige un alta interna de la api"):
        correct_suppression(
            session,
            correo.id,
            actor_email="owner@example.com",
            evidence="no era",
            motive="error_operador",
        )


def test_erase_de_gmail_no_cierra_el_dominio(session: Session) -> None:
    from core.pausa import abrir
    from core.suppression import erase_personal_data

    lead = _lead(session, "borra@gmail.com", "place-borra-gmail", "Borra Gmail")
    abrir(
        session,
        email="borra@gmail.com",
        place_id="place-borra-gmail",
        raw="pide borrar",
        now=_AHORA,
        lead_id=lead.id,
    )
    erase_personal_data(session, lead)
    correo = _baja(session, "email", "borra@gmail.com")
    lugar = _baja(session, "lead", "place-borra-gmail")
    assert correo is not None and correo.reason == "borrar_datos"
    assert lugar is not None and lugar.reason == "borrar_datos", "falta el place_id"
    assert session.scalar(select(Suppression).where(Suppression.kind == "domain")) is None
    for fila in session.scalars(select(Suppression)):
        assert fila.reason == "borrar_datos" and fila.origen == "worker", (
            fila.kind,
            fila.reason,
            fila.origen,
        )


def test_erase_si_falla_no_deja_la_baja(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.suppression import erase_personal_data

    lead = _lead(session, "contacto@estudio-rollback.cl", "place-rollback", "Rollback")
    _saliente(session, lead, "<sale-roll@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-roll@estudio.cl>",
                message_id="<roll@x>",
            )
        ],
    )
    lead_id = lead.id
    session.commit()

    def rompe(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("corta")

    monkeypatch.setattr("core.pausa.borrar_crudo_de_lead", rompe)
    with pytest.raises(RuntimeError, match="corta"):
        erase_personal_data(session, lead)
    session.rollback()
    guardado = session.get(Lead, lead_id)
    assert guardado is not None
    assert guardado.contact_email == "contacto@estudio-rollback.cl"
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all()
    assert session.scalars(select(Suppression)).all() == []


def test_subdominio_propio_si_y_gmail_solo_la_direccion(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.config import get_settings
    from worker.sending import _es_propio

    ajustes = get_settings()
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <out@correo-propio.test>")
    monkeypatch.setattr(ajustes, "outreach_imap_user", "")
    assert _es_propio("x@sub.correo-propio.test") is True
    assert _es_propio("out@correo-propio.test") is True
    assert _es_propio("x@xcorreo-propio.test") is False
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="x@sub.correo-propio.test",
                body="por favor baja SECRETO-SUB",
                intent="opt_out",
                message_id="<sub@correo-propio.test>",
            )
        ],
    )
    interno = session.scalar(select(SendPause).where(SendPause.status == "cerrado_interno"))
    assert interno is not None
    assert interno.raw_text == ""
    assert "SECRETO-SUB" not in (interno.excerpt or "")
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <out@otro-dominio.test>")
    lead = _lead(session, "persona@correo-propio.test", "place-no-nuestro", "No Nuestro")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="persona@correo-propio.test",
                body="por favor baja",
                intent="opt_out",
            )
        ],
    )
    assert is_suppressed(session, lead) is True
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <buzon@gmail.com>")
    assert _es_propio("buzon@gmail.com") is True
    assert _es_propio("otro@gmail.com") is False
    assert _es_propio("buzon@sub.gmail.com") is False


def test_borrar_datos_no_entra_en_la_lista_blanca(session: Session) -> None:
    from api.errors import ApiError
    from api.services import add_suppression, correct_suppression

    row_id = add_suppression(
        session,
        "email",
        "blanco-borra@estudio.cl",
        "borrar_datos",
        via="api",
        actor_email="svc@example.com",
    )["id"]
    _lead(session, "blanco-borra@estudio.cl", "place-blanco-borra", "Blanco Borra")
    with pytest.raises(ApiError, match="el motivo no es corregible"):
        correct_suppression(
            session,
            row_id,
            actor_email="owner@example.com",
            evidence="no era una baja",
            motive="error_operador",
        )


def test_el_crudo_interno_viejo_lo_purga_l1(session: Session) -> None:
    from datetime import timedelta

    from db.models import new_id
    from worker.retention_l1 import aplicar

    vieja = SendPause(
        id=new_id(),
        raw_text="cuerpo que no debio quedar",
        opened_at=_AHORA - timedelta(days=91),
        due_at=_AHORA,
        status="cerrado_interno",
        note="interno",
        excerpt="<viejo@x>",
        count=1,
        last_at=_AHORA,
    )
    session.add(vieja)
    session.flush()
    assert aplicar(session, _AHORA, apply=True) >= 1
    assert vieja.raw_text == ""
    assert vieja.status == "cerrado_interno"


def test_references_tras_lift_no_reabre_la_pausa(session: Session) -> None:
    from core.pausa import levantar

    lead = _lead(session, "contacto@estudio-ref2.cl", "place-ref2", "Ref2")
    _saliente(session, lead, "<sale-ref2@estudio.cl>")
    correo = InboundMail(
        from_email="",
        body="por favor baja",
        intent="opt_out",
        ilegible=True,
        raw="sin from",
        references="<sale-ref2@estudio.cl>",
        message_id="<ref2@x>",
        uid="31",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [correo])
    assert is_suppressed(session, lead) is True
    assert session.scalars(select(PauseKey)).all()
    for fila in session.scalars(select(SendPause)).all():
        levantar(session, fila.id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(ctx, [correo])
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []
    assert vencer(session, _AHORA) == 0
    assert session.scalars(select(Suppression)).all() == []


def test_direccion_sin_calce_tras_lift_no_reabre(session: Session) -> None:
    from core.pausa import levantar

    _lead(session, "contacto@estudio-suelto.cl", "place-suelto", "Suelto")
    correo = InboundMail(
        from_email="suelto@gmail.com",
        body="por favor baja",
        intent="opt_out",
        in_reply_to="<no-calza@x>",
        message_id="<suelto-1@x>",
        uid="32",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [correo])
    pausa = session.scalar(select(SendPause))
    assert pausa is not None and pausa.lead_id is None
    levantar(session, pausa.id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(ctx, [correo])
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []
    assert vencer(session, _AHORA) == 0
    assert _baja(session, "email", "suelto@gmail.com") is None
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="suelto@gmail.com",
                body="por favor baja",
                intent="opt_out",
                message_id="<suelto-2@x>",
                uid="33",
            )
        ],
    )
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all()


def test_lead_en_nuestro_dominio_no_es_interno(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.config import get_settings

    ajustes = get_settings()
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <out@correo-propio.test>")
    monkeypatch.setattr(ajustes, "outreach_imap_user", "")
    lead = _lead(session, "ventas@cliente.correo-propio.test", "place-ventas", "Ventas")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="ventas@cliente.correo-propio.test",
                body="por favor baja",
                intent="opt_out",
                message_id="<ventas@x>",
            )
        ],
    )
    assert session.scalar(select(SendPause).where(SendPause.status == "cerrado_interno")) is None
    assert is_suppressed(session, lead) is True
    assert _baja(session, "email", "ventas@cliente.correo-propio.test") is not None


def test_el_grupo_vencido_no_se_levanta(session: Session) -> None:
    from datetime import timedelta

    from core.pausa import levantar

    lead = _lead(session, "contacto@estudio-vence-g.cl", "place-vence-g", "Vence G")
    _saliente(session, lead, "<sale-vg@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-vg@estudio.cl>",
                message_id="<vg@x>",
            )
        ],
    )
    pausas = list(session.scalars(select(SendPause)))
    lead_pausa = next(fila for fila in pausas if fila.place_hash)
    ajena = next(fila for fila in pausas if fila.place_hash is None)
    lead_pausa.due_at = _AHORA + timedelta(days=2)
    ajena.due_at = _AHORA
    levantar(
        session,
        lead_pausa.id,
        "la otra ya vencio",
        actor="owner@example.com",
        grupo=True,
        now=_AHORA,
    )
    assert lead_pausa.status == "levantada"
    assert ajena.status == "abierta"
    otro = _lead(session, "contacto@estudio-vence-g2.cl", "place-vence-g2", "Vence G2")
    _saliente(session, otro, "<sale-vg2@estudio.cl>")
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="nuevo2@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-vg2@estudio.cl>",
                message_id="<vg2@x>",
            )
        ],
    )
    vencidas = [fila for fila in session.scalars(select(SendPause)) if fila.lead_id == otro.id]
    for fila in vencidas:
        fila.due_at = _AHORA
    with pytest.raises(ValueError, match="vencida"):
        levantar(
            session,
            vencidas[0].id,
            "tarde",
            actor="owner@example.com",
            grupo=True,
            now=_AHORA,
        )
    assert all(fila.status == "abierta" for fila in vencidas)


def test_la_dedupe_sin_lead_no_guarda_la_direccion(session: Session) -> None:
    from datetime import timedelta

    from worker.retention_l1 import aplicar

    correo = InboundMail(
        from_email="tercero@gmail.com",
        body="por favor baja",
        intent="opt_out",
        in_reply_to="<no-hay@x>",
        message_id="<Tercero@Gmail.com>",
        uid="33a",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [correo])
    pausa = session.scalar(select(SendPause))
    assert pausa is not None and pausa.lead_id is None
    assert not (pausa.excerpt or "").strip()
    assert "tercero@gmail.com" not in (pausa.excerpt or "")
    import hashlib

    clave = session.scalar(select(PauseKey))
    assert clave is not None
    assert clave.pause_id == pausa.id
    assert clave.key_hash == hashlib.sha256(b"tercero@gmail.com\ntercero@gmail.com\n").hexdigest()
    assert "tercero" not in clave.key_hash
    levantar(session, pausa.id, "no es baja", actor="owner@example.com", now=_AHORA)
    assert not (pausa.excerpt or "").strip()
    pausa.opened_at = _AHORA - timedelta(days=91)
    pausa.raw_text = "cuerpo que se purga"
    assert aplicar(session, _AHORA, apply=True) >= 1
    assert pausa.raw_text == ""
    assert session.scalar(select(PauseKey.key_hash)) == clave.key_hash
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="tercero@gmail.com",
                body="por favor baja",
                intent="opt_out",
                message_id="tercero@gmail.com",
                uid="33b",
            )
        ],
    )
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []


def test_segundo_message_id_sin_calce_queda_marcado(session: Session) -> None:
    primero = InboundMail(
        from_email="suelto-b34@gmail.com",
        body="por favor baja",
        intent="opt_out",
        in_reply_to="<no-calza-b34@x>",
        message_id="<b34-uno@x>",
        uid="34",
    )
    segundo = InboundMail(
        from_email="suelto-b34@gmail.com",
        body="por favor baja otra vez",
        intent="opt_out",
        in_reply_to="<no-calza-b34@x>",
        message_id="<b34-dos@x>",
        uid="35",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [primero])
    apply_inbound(ctx, [segundo])
    abiertas = list(session.scalars(select(SendPause).where(SendPause.status == "abierta")))
    assert len(abiertas) == 1
    assert abiertas[0].count == 2
    assert len(session.scalars(select(PauseKey)).all()) == 2
    levantar(session, abiertas[0].id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(ctx, [segundo])
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []
    assert vencer(session, _AHORA) == 0
    assert _baja(session, "email", "suelto-b34@gmail.com") is None


def test_sin_remitente_reentregado_no_abre_otra(session: Session) -> None:
    correo = InboundMail(
        from_email="",
        body="por favor baja",
        intent="opt_out",
        ilegible=True,
        raw="sin from",
        message_id="<sin-rem@x>",
        uid="41",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [correo])
    apply_inbound(ctx, [correo])
    pausas = list(session.scalars(select(SendPause)))
    assert len(pausas) == 1
    assert not (pausas[0].excerpt or "").strip()
    assert session.scalar(select(PauseKey)) is not None


def test_respaldo_reentregado_tras_lift_no_reabre(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rompe(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("aplica")

    monkeypatch.setattr("worker.sending._respuesta_ajena", rompe)
    correo = InboundMail(
        from_email="respaldo@gmail.com",
        body="por favor baja",
        intent="opt_out",
        message_id="<respaldo@x>",
        uid="42",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [correo])
    pausa = session.scalar(select(SendPause))
    assert pausa is not None and pausa.lead_id is None
    assert "respaldo@gmail.com" not in (pausa.excerpt or "")
    assert session.scalar(select(PauseKey)) is not None
    levantar(session, pausa.id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(ctx, [correo])
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []
    assert vencer(session, _AHORA) == 0
    assert _baja(session, "email", "respaldo@gmail.com") is None


def test_sin_message_id_la_huella_no_colapsa_dos_correos(session: Session) -> None:
    uno = InboundMail(
        from_email="huella@gmail.com",
        body="por favor baja uno",
        intent="opt_out",
        subject="Re",
        sent_on="lunes",
        message_id="",
        in_reply_to="<no-huella@x>",
    )
    dos = InboundMail(
        from_email="huella@gmail.com",
        body="por favor baja dos",
        intent="opt_out",
        subject="Re",
        sent_on="lunes",
        message_id="",
        in_reply_to="<no-huella@x>",
    )
    ctx = _ctx(session)
    apply_inbound(ctx, [uno])
    apply_inbound(ctx, [dos])
    assert len(session.scalars(select(PauseKey)).all()) == 2
    assert len(session.scalars(select(SendPause)).all()) == 1


def test_baja_en_subdominio_propio_no_cierra_el_dominio(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.config import get_settings

    ajustes = get_settings()
    monkeypatch.setattr(ajustes, "outreach_from", "Agencia <out@correo-propio.test>")
    monkeypatch.setattr(ajustes, "outreach_imap_user", "")
    lead = _lead(session, "ventas@cliente.correo-propio.test", "place-sub-propio", "Sub Propio")
    lead.website_url = "https://correo-propio.test"
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="ventas@cliente.correo-propio.test",
                body="por favor baja",
                intent="opt_out",
                message_id="<sub-propio@x>",
            )
        ],
    )
    assert _baja(session, "email", "ventas@cliente.correo-propio.test") is not None
    assert _baja(session, "lead", "place-sub-propio") is not None
    assert session.scalar(select(Suppression).where(Suppression.kind == "domain")) is None
    pegado = _lead(session, "ventas@xcorreo-propio.test", "place-pegado", "Pegado")
    pegado.website_url = "https://xcorreo-propio.test"
    apply_inbound(
        _ctx(session),
        [
            InboundMail(
                from_email="ventas@xcorreo-propio.test",
                body="por favor baja",
                intent="opt_out",
                message_id="<pegado@x>",
            )
        ],
    )
    assert _baja(session, "domain", "xcorreo-propio.test") is not None


def test_el_mismo_message_id_pausa_a_cada_lead(session: Session) -> None:
    bea = _lead(session, "bea@estudio-bea.cl", "place-bea", "Bea")
    carla = _lead(session, "carla@estudio-carla.cl", "place-carla", "Carla")
    _saliente(session, bea, "<sale-bea@estudio.cl>")
    _saliente(session, carla, "<sale-carla@estudio.cl>")
    ctx = _ctx(session)
    comun = dict(body="por favor baja", intent="opt_out", message_id="<1@localhost>")
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="otro@gmail.com",
                in_reply_to="<sale-bea@estudio.cl>",
                **comun,
            )
        ],
    )
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="otro@gmail.com",
                in_reply_to="<sale-carla@estudio.cl>",
                **comun,
            )
        ],
    )
    assert is_suppressed(session, bea) is True
    assert is_suppressed(session, carla) is True
    assert {fila.lead_id for fila in session.scalars(select(SendPause))} >= {bea.id, carla.id}


def test_el_mismo_message_id_pausa_cada_direccion_sin_calce(session: Session) -> None:
    ctx = _ctx(session)
    for direccion in ("una@gmail.com", "otra@gmail.com"):
        apply_inbound(
            ctx,
            [
                InboundMail(
                    from_email=direccion,
                    body="por favor baja",
                    intent="opt_out",
                    in_reply_to="<no-calza-b36@x>",
                    message_id="<1@localhost>",
                )
            ],
        )
    pausas = list(session.scalars(select(SendPause)))
    assert len(pausas) == 2
    assert len({fila.email_hash for fila in pausas}) == 2


def test_respaldo_marca_el_segundo_id(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def rompe(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("aplica")

    monkeypatch.setattr("worker.sending._respuesta_ajena", rompe)
    ctx = _ctx(session)
    primero = InboundMail(
        from_email="respaldo-b37@gmail.com",
        body="por favor baja",
        intent="opt_out",
        message_id="<b37-uno@x>",
        uid="71",
    )
    segundo = InboundMail(
        from_email="respaldo-b37@gmail.com",
        body="por favor baja otra",
        intent="opt_out",
        message_id="<b37-dos@x>",
        uid="72",
    )
    apply_inbound(ctx, [primero])
    apply_inbound(ctx, [segundo])
    pausa = session.scalar(select(SendPause).where(SendPause.status == "abierta"))
    assert pausa is not None
    levantar(session, pausa.id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(ctx, [segundo])
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []


def test_la_baja_del_propio_no_la_tapa_un_message_id_ajeno(session: Session) -> None:
    bea = _lead(session, "bea@estudio-bea-f1.cl", "place-bea-f1", "Bea F1")
    _saliente(session, bea, "<sale-bea-f1@estudio.cl>")
    ctx = _ctx(session)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="x@otra.cl",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-bea-f1@estudio.cl>",
                message_id="<1@localhost>",
            )
        ],
    )
    assert is_suppressed(session, bea) is True
    assert session.scalars(select(Suppression)).all() == []
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="bea@estudio-bea-f1.cl",
                body="por favor baja",
                intent="opt_out",
                message_id="<1@localhost>",
            )
        ],
    )
    assert _baja(session, "email", "bea@estudio-bea-f1.cl") is not None


@pytest.mark.parametrize(
    "desde",
    [
        "Nombre <x@otra.cl>",
        '"Nombre Apellido" <x@otra.cl>',
        "<x@otra.cl>",
        "x@otra.cl",
    ],
)
def test_from_con_nombre_tras_lift_no_reabre(session: Session, desde: str) -> None:
    ctx = _ctx(session)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email=desde,
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<no-nombre@x>",
                message_id="<nombre@x>",
            )
        ],
    )
    pausa = session.scalar(select(SendPause))
    assert pausa is not None
    levantar(session, pausa.id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="x@otra.cl",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<no-nombre@x>",
                message_id="<nombre@x>",
            )
        ],
    )
    assert len(session.scalars(select(PauseKey)).all()) == 1
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []


def test_reentrega_con_remitente_en_mayusculas(session: Session) -> None:
    ctx = _ctx(session)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="  X@Otra.CL  ",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<no-mayus@x>",
                message_id="<mayus@x>",
            )
        ],
    )
    pausa = session.scalar(select(SendPause))
    assert pausa is not None
    levantar(session, pausa.id, "no es baja", actor="owner@example.com", now=_AHORA)
    apply_inbound(
        ctx,
        [
            InboundMail(
                from_email="x@otra.cl",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<no-mayus@x>",
                message_id="<mayus@x>",
            )
        ],
    )
    assert session.scalars(select(SendPause).where(SendPause.status == "abierta")).all() == []

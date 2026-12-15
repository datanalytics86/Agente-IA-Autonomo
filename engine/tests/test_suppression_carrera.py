"""Carrera entre la corrección y la baja del titular. Solo Postgres.

El job postgres-restore del CI lo corre en una base nueva. En local:

    TEST_DATABASE_URL=postgresql+psycopg://USUARIO@127.0.0.1:5432/NOMBRE \\
      python -m pytest tests/test_suppression_carrera.py -q
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

import pytest
from sqlalchemy import create_engine, select, text

from api.errors import ApiError
from api.services import correct_suppression
from core.config import reset_settings
from core.suppression import is_suppressed, record_opt_out
from db.models import Lead, Suppression
from db.repositories import LeadRepository, SuppressionRepository
from db.session import create_all, reset_engine, session_scope

_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _URL.startswith("postgres"),
    reason="la carrera de la baja se prueba en Postgres con TEST_DATABASE_URL",
)


def _pausa(primera: threading.Event, soltar: threading.Event) -> Callable[[], None]:
    def esperar() -> None:
        if not primera.is_set():
            primera.set()
            assert soltar.wait(8)

    return esperar


def _hay_espera(engine: object) -> bool:
    with engine.connect() as conn:  # type: ignore[attr-defined]
        return bool(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ).scalar_one()
        )


def _preparar(email: str) -> str:
    reset_settings()
    reset_engine()
    create_all()
    with session_scope() as session:
        lead = LeadRepository(session).add(
            Lead(
                source="outbound_demo",
                business=f"Carrera {email}",
                category="estudio",
                city="Santiago",
                commune="Providencia",
                opportunity_score=10,
                status="enviado",
                estimated_value_clp=100_000,
                high_value=False,
                tone="tu",
                contact_email=email,
                place_id=f"place-{email.split('@')[0]}",
            )
        )
        fila = SuppressionRepository(session).add("email", email, reason="manual", source="admin")
        fila.origen = "api"
        fila.reason = "error_operador"
        lead_id = lead.id
        row_id = fila.id
    return row_id if lead_id else row_id


def _correr(email: str, primero_correccion: bool) -> None:
    from db import repositories

    row_id = _preparar(email)
    primera = threading.Event()
    soltar = threading.Event()
    errores: list[BaseException] = []
    repositories._tras_bloquear = _pausa(primera, soltar)

    def correccion() -> None:
        try:
            with session_scope() as session:
                correct_suppression(
                    session,
                    row_id,
                    actor_email="owner@example.com",
                    evidence="alta equivocada",
                    motive="error del operador",
                )
        except ApiError:
            return
        except BaseException as exc:
            errores.append(exc)

    def baja() -> None:
        try:
            with session_scope() as session:
                lead = session.scalar(select(Lead).where(Lead.contact_email == email))
                assert lead is not None
                record_opt_out(session, lead, channel="email", reason="opt-out", text="basta")
        except BaseException as exc:
            errores.append(exc)

    primero = threading.Thread(target=correccion if primero_correccion else baja)
    segundo = threading.Thread(target=baja if primero_correccion else correccion)
    try:
        primero.start()
        assert primera.wait(5)
        segundo.start()
        engine = create_engine(_URL)
        for _ in range(50):
            if _hay_espera(engine):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("la segunda sesión no quedó esperando el lock")
    finally:
        soltar.set()
        primero.join(8)
        segundo.join(8)
        repositories._tras_bloquear = lambda: None
    assert errores == []
    with session_scope() as session:
        fila = session.get(Suppression, row_id)
        assert fila is not None
        assert fila.corrected_at is None
        assert fila.origen == "worker"
        assert is_suppressed(session, type("Ficha", (), {"contact_email": email})()) is True


def test_carrera_correccion_primero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    _correr("primero-correccion@gmail.com", True)


def test_lock_timeout_vuelve_a_fijarse_tras_el_savepoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    reset_settings()
    reset_engine()
    create_all()
    with session_scope() as session:
        SuppressionRepository(session).add(
            "email", "timeout@gmail.com", reason="baja", source="test"
        )
    with session_scope() as session:
        repo = SuppressionRepository(session)
        try:
            with session.begin_nested():
                repo.find("email", "timeout@gmail.com", lock=True)
                raise RuntimeError("revierte el savepoint")
        except RuntimeError:
            pass
        repo.find("email", "timeout@gmail.com", lock=True)
        actual = session.execute(text("SELECT current_setting('lock_timeout')")).scalar_one()
    assert actual in {"5s", "5000ms"}


def test_carrera_baja_primero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    _correr("primero-baja@gmail.com", False)


def _carrera_insert(email: str, primero_panel: bool) -> None:
    from api.services import add_suppression
    from db import repositories

    reset_settings()
    reset_engine()
    create_all()
    with session_scope() as session:
        LeadRepository(session).add(
            Lead(
                source="outbound_demo",
                business=f"Insert {email}",
                category="estudio",
                city="Santiago",
                commune="Providencia",
                opportunity_score=10,
                status="enviado",
                estimated_value_clp=100_000,
                high_value=False,
                tone="tu",
                contact_email=email,
                place_id=f"place-{email.split('@')[0]}",
            )
        )
    primera = threading.Event()
    soltar = threading.Event()
    errores: list[BaseException] = []
    repositories._tras_insertar = _pausa(primera, soltar)

    def panel() -> None:
        try:
            with session_scope() as session:
                add_suppression(
                    session,
                    "email",
                    email,
                    "error_operador",
                    via="api",
                    actor_email="owner@example.com",
                )
        except BaseException as exc:
            errores.append(exc)

    def baja() -> None:
        try:
            with session_scope() as session:
                lead = session.scalar(select(Lead).where(Lead.contact_email == email))
                assert lead is not None
                record_opt_out(session, lead, channel="email", reason="opt-out", text="basta")
        except BaseException as exc:
            errores.append(exc)

    primero = threading.Thread(target=panel if primero_panel else baja)
    segundo = threading.Thread(target=baja if primero_panel else panel)
    engine = create_engine(_URL)
    try:
        primero.start()
        assert primera.wait(5)
        segundo.start()
        for _ in range(50):
            if _hay_espera(engine):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("la segunda sesión no quedó esperando el lock")
    finally:
        soltar.set()
        primero.join(8)
        segundo.join(8)
        repositories._tras_insertar = lambda: None
        engine.dispose()
    assert errores == []
    with session_scope() as session:
        fila = SuppressionRepository(session).find("email", email)
        assert fila is not None
        assert fila.origen == "worker"
        assert fila.corrected_at is None
        assert is_suppressed(session, type("Ficha", (), {"contact_email": email})()) is True


def test_carrera_insert_panel_primero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    _carrera_insert("insert-panel@gmail.com", True)


def test_carrera_insert_baja_primero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    _carrera_insert("insert-baja@gmail.com", False)


def test_dos_bajas_con_dominios_cruzados(monkeypatch: pytest.MonkeyPatch) -> None:
    from db import repositories

    monkeypatch.setenv("DATABASE_URL", _URL)
    reset_settings()
    reset_engine()
    create_all()
    pares = (
        ("ana@alfa.cl", "https://beta.cl", "place-ana"),
        ("bea@beta.cl", "https://alfa.cl", "place-bea"),
    )
    with session_scope() as session:
        for email, sitio, place in pares:
            LeadRepository(session).add(
                Lead(
                    source="outbound_demo",
                    business=email,
                    category="estudio",
                    city="Santiago",
                    commune="Providencia",
                    opportunity_score=10,
                    status="enviado",
                    estimated_value_clp=100_000,
                    high_value=False,
                    tone="tu",
                    contact_email=email,
                    website_url=sitio,
                    place_id=place,
                )
            )
    primera = threading.Event()
    soltar = threading.Event()
    errores: list[BaseException] = []
    repositories._tras_insertar = _pausa(primera, soltar)

    def baja(email: str) -> None:
        try:
            with session_scope() as session:
                lead = session.scalar(select(Lead).where(Lead.contact_email == email))
                assert lead is not None
                record_opt_out(session, lead, channel="email", reason="baja", text="basta")
        except BaseException as exc:
            errores.append(exc)

    uno = threading.Thread(target=baja, args=("ana@alfa.cl",))
    dos = threading.Thread(target=baja, args=("bea@beta.cl",))
    engine = create_engine(_URL)
    try:
        uno.start()
        assert primera.wait(5)
        dos.start()
        for _ in range(50):
            if _hay_espera(engine):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("la segunda baja no quedó esperando el lock")
    finally:
        soltar.set()
        uno.join(8)
        dos.join(8)
        repositories._tras_insertar = lambda: None
        engine.dispose()
    assert errores == []
    with session_scope() as session:
        repo = SuppressionRepository(session)
        for email, _sitio, place in pares:
            fila = repo.find("email", email)
            assert fila is not None
            assert fila.origen == "worker"
            assert fila.corrected_at is None
            assert repo.contains("lead", place) is True
            assert is_suppressed(session, type("Ficha", (), {"contact_email": email})()) is True

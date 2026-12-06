"""Carrera entre la corrección y la baja del titular. Solo Postgres.

El CI del engine usa SQLite y se salta este archivo. Para correrlo:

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
        fila.origen = "operador"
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
        assert fila.origen == "titular"
        assert is_suppressed(session, type("Ficha", (), {"contact_email": email})()) is True


def test_carrera_correccion_primero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    _correr("primero-correccion@gmail.com", True)


def test_carrera_baja_primero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", _URL)
    _correr("primero-baja@gmail.com", False)

"""El trigger de suppression_corrections rechaza UPDATE, DELETE y TRUNCATE.

Solo Postgres. El job de la carrera lo corre sobre una base nueva:

    TEST_DATABASE_URL=postgresql+psycopg://USUARIO@127.0.0.1:5432/NOMBRE \\
      python -m pytest tests/test_suppression_trigger.py -q
"""

from __future__ import annotations

import os
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _URL.startswith("postgres"),
    reason="el trigger de auditoría se prueba en Postgres con TEST_DATABASE_URL",
)


def _base_nueva() -> tuple[str, str]:
    nombre = "audit_" + uuid4().hex[:12]
    admin = _URL.rsplit("/", 1)[0] + "/postgres"
    motor = create_engine(admin, isolation_level="AUTOCOMMIT")
    with motor.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{nombre}"'))
    motor.dispose()
    return nombre, _URL.rsplit("/", 1)[0] + "/" + nombre


def _borrar(nombre: str) -> None:
    admin = _URL.rsplit("/", 1)[0] + "/postgres"
    motor = create_engine(admin, isolation_level="AUTOCOMMIT")
    with motor.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{nombre}" WITH (FORCE)'))
    motor.dispose()


def test_la_auditoria_rechaza_update_delete_y_truncate() -> None:
    nombre, url = _base_nueva()
    try:
        entorno = os.environ.copy()
        entorno["DATABASE_URL"] = url
        subida = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            check=False,
            capture_output=True,
            text=True,
            env=entorno,
        )
        assert subida.returncode == 0, subida.stderr
        motor = create_engine(url)
        with motor.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO suppression_corrections "
                    "(id, suppression_id, actor_email, at, motive, evidence, result) "
                    "VALUES ('c1', 's1', 'owner@example.com', now(), 'baja', 'nota', "
                    "'manual_titular')"
                )
            )
        for sentencia in (
            "UPDATE suppression_corrections SET motive = 'otra' WHERE id = 'c1'",
            "DELETE FROM suppression_corrections WHERE id = 'c1'",
            "TRUNCATE suppression_corrections",
        ):
            with pytest.raises(DBAPIError, match="solo inserción"):
                with motor.begin() as conn:
                    conn.execute(text(sentencia))
        with motor.connect() as conn:
            filas = conn.execute(text("SELECT id, motive FROM suppression_corrections")).all()
        motor.dispose()
        assert filas == [("c1", "baja")]
    finally:
        _borrar(nombre)

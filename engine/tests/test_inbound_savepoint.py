"""Un flush inválido no debe abortar el correo anterior. Solo Postgres.

SQLite no trunca VARCHAR ni deja la transacción inutilizable, así que este
archivo se salta fuera de Postgres. El job postgres-restore lo corre:

    TEST_DATABASE_URL=postgresql+psycopg://USUARIO@127.0.0.1:5432/NOMBRE \\
      python -m pytest tests/test_inbound_savepoint.py -q
"""

from __future__ import annotations

import os
import random
import threading
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from core.config import reset_settings
from db.models import Lead, Message, PauseKey, SendPause
from db.repositories import LeadRepository, MessageRepository
from db.session import create_all, get_engine, reset_engine, session_scope
from worker.clock import FakeClock
from worker.defaults import build_default_ports
from worker.ports import InboundMail, JobContext
from worker.sending import apply_inbound

_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _URL.startswith("postgres"),
    reason="el savepoint del inbound se prueba en Postgres con TEST_DATABASE_URL",
)


def _base_nueva() -> tuple[str, str]:
    nombre = "inbound_" + uuid4().hex[:12]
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


def _lead(session: Session, *, business: str, email: str, place: str) -> Lead:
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


def test_un_correo_malo_no_revierte_al_anterior(monkeypatch: pytest.MonkeyPatch) -> None:
    nombre, url = _base_nueva()
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings()
    reset_engine()
    try:
        create_all()
        with session_scope() as session:
            bueno = _lead(
                session,
                business="Uno Inbound",
                email="uno-savepoint@estudio.cl",
                place="place-uno-savepoint",
            )
            _lead(
                session,
                business="Dos Inbound",
                email="dos-savepoint@estudio.cl",
                place="place-dos-savepoint",
            )
            ctx = JobContext(
                session=session,
                clock=FakeClock(datetime(2026, 3, 3, 10, 0, tzinfo=UTC)),
                rng=random.Random(1),
                ports=build_default_ports(),
            )
            handled = apply_inbound(
                ctx,
                [
                    InboundMail(
                        from_email="uno-savepoint@estudio.cl",
                        body="me interesa",
                        intent="interesado",
                        message_id="<uno-savepoint@estudio.cl>",
                    ),
                    InboundMail(
                        from_email="dos-savepoint@estudio.cl",
                        body="también me interesa",
                        intent="x" * 80,
                        message_id="<dos-savepoint@estudio.cl>",
                    ),
                ],
            )
            assert handled == 1
            entrantes = [
                row
                for row in MessageRepository(session).list(lead_id=bueno.id)
                if row.direction == "in"
            ]
            assert len(entrantes) == 1
            assert entrantes[0].body_text == "me interesa"
            from worker.sending import _huella

            assert entrantes[0].provider_message_id == _huella(
                InboundMail(
                    from_email="uno-savepoint@estudio.cl",
                    body="me interesa",
                    intent="interesado",
                    message_id="<uno-savepoint@estudio.cl>",
                ),
                bueno.id,
            )
            malos = session.scalars(select(Message).where(Message.intent.like("xxx%"))).all()
            assert malos == []
    finally:
        reset_engine()
        reset_settings()
        _borrar(nombre)


def test_un_nulo_no_revierte_el_lote(monkeypatch: pytest.MonkeyPatch) -> None:
    nombre, url = _base_nueva()
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings()
    reset_engine()
    try:
        create_all()
        with session_scope() as session:
            bueno = _lead(
                session,
                business="Uno Nulo",
                email="uno-nulo@estudio.cl",
                place="place-uno-nulo",
            )
            _lead(
                session,
                business="Dos Nulo",
                email="dos-nulo@estudio.cl",
                place="place-dos-nulo",
            )
            ctx = JobContext(
                session=session,
                clock=FakeClock(datetime(2026, 3, 3, 10, 0, tzinfo=UTC)),
                rng=random.Random(1),
                ports=build_default_ports(),
            )
            apply_inbound(
                ctx,
                [
                    InboundMail(
                        from_email="uno-nulo@estudio.cl",
                        body="me interesa",
                        intent="interesado",
                        message_id="<uno-nulo@estudio.cl>",
                    ),
                    InboundMail(
                        from_email="dos-nulo@estudio.cl",
                        body="por favor baja\x00",
                        intent="opt_out",
                        message_id="<dos-nulo@estudio.cl>",
                    ),
                ],
            )
            primero = [
                row
                for row in MessageRepository(session).list(lead_id=bueno.id)
                if row.direction == "in"
            ]
            assert len(primero) == 1
            segundo = session.scalars(
                select(Message).where(Message.body_text.contains("baja"))
            ).all()
            assert segundo
            assert "\x00" not in (segundo[0].body_text or "")
    finally:
        reset_engine()
        reset_settings()
        _borrar(nombre)


def test_downgrade_de_extracto_es_atomico_en_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys
    from pathlib import Path

    from sqlalchemy import inspect

    nombre, url = _base_nueva()
    monkeypatch.setenv("DATABASE_URL", url)
    env = os.environ.copy()
    engine_dir = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=engine_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    try:
        subida = alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr + subida.stdout
        motor = create_engine(url)
        with motor.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO send_pauses "
                    "(id, raw_text, opened_at, due_at, status, count, last_at, "
                    "excerpt, actor_email, lead_id) "
                    "VALUES ('p1', 'crudo', '2026-03-02 15:00:00+00', "
                    "'2026-03-04 15:00:00+00', 'baja', 1, '2026-03-04 15:00:00+00', "
                    "'pidió la baja', 'owner@example.com', 'lead-1')"
                )
            )
            cabeza = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        motor.dispose()
        bajada = alembic("downgrade", "e4b1c0d92a17")
        assert bajada.returncode != 0
        assert "no los borra" in bajada.stderr + bajada.stdout
        motor = create_engine(url)
        with motor.connect() as conn:
            fila = conn.execute(
                text("SELECT excerpt, actor_email, lead_id FROM send_pauses WHERE id = 'p1'")
            ).one()
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        motor.dispose()
        assert fila == ("pidió la baja", "owner@example.com", "lead-1")
        assert version == cabeza
        motor = create_engine(url)
        with motor.begin() as conn:
            conn.execute(text("DELETE FROM send_pauses"))
        motor.dispose()
        vacia = alembic("downgrade", "e4b1c0d92a17")
        assert vacia.returncode == 0, vacia.stderr + vacia.stdout
        motor = create_engine(url)
        columnas = {col["name"] for col in inspect(motor).get_columns("send_pauses")}
        motor.dispose()
        assert "excerpt" not in columnas
        assert "actor_email" not in columnas
        assert "lead_id" not in columnas
    finally:
        _borrar(nombre)


def test_downgrade_de_grupo_no_borra_en_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys
    from pathlib import Path

    nombre, url = _base_nueva()
    monkeypatch.setenv("DATABASE_URL", url)
    env = os.environ.copy()
    engine_dir = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=engine_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    try:
        subida = alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr + subida.stdout
        motor = create_engine(url)
        with motor.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO send_pauses "
                    "(id, raw_text, opened_at, due_at, status, count, last_at, group_id) "
                    "VALUES ('g1', '', '2026-03-02 15:00:00+00', '2026-03-04 15:00:00+00', "
                    "'abierta', 1, '2026-03-02 15:00:00+00', 'grupo-1')"
                )
            )
        motor.dispose()
        bajada = alembic("downgrade", "f7c2a1e04b56")
        assert bajada.returncode != 0
        assert "no lo borra" in bajada.stderr + bajada.stdout
        motor = create_engine(url)
        with motor.connect() as conn:
            grupo = conn.execute(
                text("SELECT group_id FROM send_pauses WHERE id = 'g1'")
            ).scalar_one()
        motor.dispose()
        assert grupo == "grupo-1"
    finally:
        _borrar(nombre)


@pytest.mark.parametrize(
    ("conexiones", "con_lead"),
    [(2, False), (2, True), (4, False), (4, True)],
)
def test_dos_conexiones_dejan_una_pausa(
    monkeypatch: pytest.MonkeyPatch, conexiones: int, con_lead: bool
) -> None:
    """Varios workers, el mismo correo. Una pausa ganadora, una clave, todos con ack."""
    nombre, url = _base_nueva()
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings()
    reset_engine()
    try:
        create_all()
        with get_engine().begin() as conn:
            conn.execute(
                text(
                    "CREATE FUNCTION espera_carrera() RETURNS trigger LANGUAGE plpgsql AS $$ "
                    "BEGIN PERFORM pg_sleep(1); RETURN NEW; END $$"
                )
            )
            conn.execute(
                text(
                    "CREATE TRIGGER espera_carrera BEFORE INSERT ON pause_keys "
                    "FOR EACH ROW EXECUTE PROCEDURE espera_carrera()"
                )
            )
        if con_lead:
            with session_scope() as sesion:
                lead = _lead(
                    sesion,
                    business=f"Carrera {conexiones}",
                    email="bea@estudio-carrera.cl",
                    place=f"place-carrera-{conexiones}",
                )
                sesion.add(
                    Message(
                        lead_id=lead.id,
                        thread_id=lead.id,
                        direction="out",
                        channel="email_outreach",
                        status="sent",
                        body_text="hola",
                        provider_message_id="<sale-carrera@estudio.cl>",
                    )
                )
        excluidos: list[str] = []
        errores: list[BaseException] = []
        barrera = threading.Barrier(conexiones)

        class _Puerto:
            def excluir_ack(self, uid: str) -> None:
                excluidos.append(uid)

        def correr() -> None:
            barrera.wait(timeout=15)
            correo = InboundMail(
                from_email="x@otra.cl" if con_lead else "carrera@gmail.com",
                body="por favor baja",
                intent="opt_out",
                in_reply_to="<sale-carrera@estudio.cl>" if con_lead else "<no-carrera-real@x>",
                message_id="<carrera-real@x>",
                uid="b38",
            )
            try:
                with session_scope() as sesion:
                    ctx = JobContext(
                        session=sesion,
                        clock=FakeClock(datetime(2026, 3, 2, 15, 0, tzinfo=UTC)),
                        rng=random.Random(1),
                        ports=build_default_ports(),
                    )
                    ctx.ports.inbound = _Puerto()  # type: ignore[assignment]
                    apply_inbound(ctx, [correo])
            except Exception as exc:
                errores.append(exc)

        hilos = [threading.Thread(target=correr) for _ in range(conexiones)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout=40)
        assert not any(hilo.is_alive() for hilo in hilos)
        assert errores == []
        assert excluidos == []
        with session_scope() as sesion:
            abiertas = list(sesion.scalars(select(SendPause).where(SendPause.status == "abierta")))
            claves = list(sesion.scalars(select(PauseKey)))
            assert len(claves) == 1
            if con_lead:
                assert len({pausa.group_id for pausa in abiertas}) == 1
            else:
                assert len(abiertas) == 1
            ganadora = sesion.get(SendPause, claves[0].pause_id)
            assert ganadora is not None and ganadora.count == conexiones
    finally:
        reset_engine()
        reset_settings()
        _borrar(nombre)


def test_downgrade_de_clave_no_borra_en_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys
    from pathlib import Path

    from sqlalchemy import inspect

    nombre, url = _base_nueva()
    monkeypatch.setenv("DATABASE_URL", url)
    env = os.environ.copy()
    engine_dir = Path(__file__).resolve().parents[1]

    def alembic(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=engine_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    try:
        subida = alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr + subida.stdout
        motor = create_engine(url)
        with motor.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO pause_keys (id, key_hash, pause_id, group_id, created_at) "
                    "VALUES ('k1', 'abc123', 'p1', 'grupo-1', '2026-03-02 15:00:00+00')"
                )
            )
            cabeza = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        motor.dispose()
        bajada = alembic("downgrade", "a9e5c2d18b40")
        assert bajada.returncode != 0
        assert "no las borra" in bajada.stderr + bajada.stdout
        motor = create_engine(url)
        with motor.connect() as conn:
            huella = conn.execute(
                text("SELECT key_hash FROM pause_keys WHERE id = 'k1'")
            ).scalar_one()
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        motor.dispose()
        assert huella == "abc123"
        assert version == cabeza
        motor = create_engine(url)
        with motor.begin() as conn:
            conn.execute(text("DELETE FROM pause_keys"))
        motor.dispose()
        vacia = alembic("downgrade", "a9e5c2d18b40")
        assert vacia.returncode == 0, vacia.stderr + vacia.stdout
        motor = create_engine(url)
        nombres = set(inspect(motor).get_table_names())
        motor.dispose()
        assert "pause_keys" not in nombres
    finally:
        _borrar(nombre)

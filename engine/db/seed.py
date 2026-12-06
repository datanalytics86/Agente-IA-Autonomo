"""Siembra sending_armed detenido. Una segunda corrida no lo duplica ni lo pisa."""

from __future__ import annotations

from db.models import Setting
from db.repositories import SettingsRepository
from db.session import create_all, reset_engine, session_scope


def main() -> int:
    create_all()
    try:
        with session_scope() as session:
            current = session.get(Setting, "sending_armed")
            if current is None:
                SettingsRepository(session).put("sending_armed", False, updated_by="seed")
                print("seed: sending_armed=false")
            else:
                print("seed: sending_armed ya existe")
    finally:
        reset_engine()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

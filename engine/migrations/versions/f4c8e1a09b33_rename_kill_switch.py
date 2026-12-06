"""renombra la clave kill_switch a sending_armed

Revision ID: f4c8e1a09b33
Revises: d7e2a91c4b08
Create Date: 2026-12-06 12:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4c8e1a09b33"
down_revision: str | None = "d7e2a91c4b08"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _mover(origen: str, destino: str) -> None:
    conn = op.get_bind()
    presente = conn.execute(
        sa.text("SELECT 1 FROM settings_kv WHERE key = :clave"),
        {"clave": origen},
    ).first()
    if presente is None:
        return
    conn.execute(sa.text("DELETE FROM settings_kv WHERE key = :clave"), {"clave": destino})
    conn.execute(
        sa.text("UPDATE settings_kv SET key = :destino WHERE key = :origen"),
        {"destino": destino, "origen": origen},
    )


def upgrade() -> None:
    _mover("kill_switch", "sending_armed")


def downgrade() -> None:
    _mover("sending_armed", "kill_switch")

"""deja sending_armed detenido

Revision ID: a91c0e44b2d7
Revises: f4c8e1a09b33
Create Date: 2026-12-06 13:50:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a91c0e44b2d7"
down_revision: str | None = "f4c8e1a09b33"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    presente = conn.execute(
        sa.text("SELECT 1 FROM settings_kv WHERE key = 'sending_armed'")
    ).first()
    if presente is None:
        return
    conn.execute(
        sa.text("UPDATE settings_kv SET value = :valor WHERE key = 'sending_armed'").bindparams(
            sa.bindparam("valor", type_=sa.JSON())
        ),
        {"valor": False},
    )


def downgrade() -> None:
    return

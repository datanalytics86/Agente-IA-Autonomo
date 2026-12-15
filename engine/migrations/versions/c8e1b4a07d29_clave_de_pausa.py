"""huella de cada correo visto. No borra filas.

El downgrade cuenta pause_keys antes de cualquier DROP. Si hay filas, se niega.

Revision ID: c8e1b4a07d29
Revises: a9e5c2d18b40
Create Date: 2026-12-15 14:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8e1b4a07d29"
down_revision: str | None = "a9e5c2d18b40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pause_keys",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("pause_id", sa.String(length=64), nullable=True),
        sa.Column("group_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pause_keys")),
        sa.UniqueConstraint("key_hash", name="uq_pause_keys_key_hash"),
    )


def downgrade() -> None:
    filas = op.get_bind().execute(sa.text("SELECT count(*) FROM pause_keys")).scalar_one()
    if filas:
        raise RuntimeError("pause_keys tiene filas; el downgrade no las borra")
    op.drop_table("pause_keys")

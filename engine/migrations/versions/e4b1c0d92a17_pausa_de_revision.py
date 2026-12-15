"""pausa preventiva de revisión, sin borrar supresiones

Revision ID: e4b1c0d92a17
Revises: c1a7e3b90d28
Create Date: 2026-12-15 11:40:00.000000

El downgrade no borra filas: si hay pausas, se niega.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4b1c0d92a17"
down_revision: str | None = "c1a7e3b90d28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "send_pauses",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("email_hash", sa.String(length=64), nullable=True),
        sa.Column("place_hash", sa.String(length=64), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="abierta"),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_send_pauses")),
    )


def downgrade() -> None:
    filas = op.get_bind().execute(sa.text("SELECT count(*) FROM send_pauses")).scalar_one()
    if filas:
        raise RuntimeError("send_pauses tiene filas; el downgrade no las borra")
    op.drop_table("send_pauses")

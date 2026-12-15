"""grupo de las dos pausas del mismo correo. No borra filas.

El downgrade cuenta group_id antes de cualquier ALTER. Si hay dato, se niega.

Revision ID: a9e5c2d18b40
Revises: f7c2a1e04b56
Create Date: 2026-12-15 13:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9e5c2d18b40"
down_revision: str | None = "f7c2a1e04b56"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("send_pauses") as batch:
        batch.add_column(sa.Column("group_id", sa.String(length=64), nullable=True))


def downgrade() -> None:
    ocupadas = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM send_pauses WHERE group_id IS NOT NULL"))
        .scalar_one()
    )
    if ocupadas:
        raise RuntimeError("send_pauses tiene grupo; el downgrade no lo borra")
    with op.batch_alter_table("send_pauses") as batch:
        batch.drop_column("group_id")

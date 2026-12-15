"""extracto, actor y lead de la pausa. No borra filas.

Revision ID: f7c2a1e04b56
Revises: e4b1c0d92a17
Create Date: 2026-12-15 12:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7c2a1e04b56"
down_revision: str | None = "e4b1c0d92a17"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("send_pauses") as batch:
        batch.add_column(sa.Column("excerpt", sa.Text(), nullable=True))
        batch.add_column(sa.Column("actor_email", sa.String(length=320), nullable=True))
        batch.add_column(sa.Column("lead_id", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("send_pauses") as batch:
        batch.drop_column("lead_id")
        batch.drop_column("actor_email")
        batch.drop_column("excerpt")

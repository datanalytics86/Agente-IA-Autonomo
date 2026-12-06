"""origen titular u operador en la supresión

Revision ID: c1a7e3b90d28
Revises: b6d2f0a18c45
Create Date: 2026-12-06 15:40:00.000000

Las filas que ya existen quedan con origen vacío: se leen como del titular.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c1a7e3b90d28"
down_revision: str | None = "b6d2f0a18c45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("suppression") as batch:
        batch.add_column(sa.Column("origen", sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("suppression") as batch:
        batch.drop_column("origen")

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


def upgrade() -> None:
    op.execute(sa.text("UPDATE settings_kv SET key = 'sending_armed' WHERE key = 'kill_switch'"))


def downgrade() -> None:
    op.execute(sa.text("UPDATE settings_kv SET key = 'kill_switch' WHERE key = 'sending_armed'"))

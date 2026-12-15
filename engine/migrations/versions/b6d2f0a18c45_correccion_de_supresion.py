"""corrección de una supresión, sin borrar filas

Revision ID: b6d2f0a18c45
Revises: a91c0e44b2d7
Create Date: 2026-12-06 15:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6d2f0a18c45"
down_revision: str | None = "a91c0e44b2d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REJECT = """
CREATE OR REPLACE FUNCTION suppression_corrections_reject_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'suppression_corrections es de solo inserción';
END;
$$
"""

_TRIGGER = """
CREATE TRIGGER suppression_corrections_no_write
BEFORE UPDATE OR DELETE ON suppression_corrections
FOR EACH ROW
EXECUTE FUNCTION suppression_corrections_reject_write()
"""

_TRUNCATE = """
CREATE TRIGGER suppression_corrections_no_truncate
BEFORE TRUNCATE ON suppression_corrections
FOR EACH STATEMENT
EXECUTE FUNCTION suppression_corrections_reject_write()
"""


def upgrade() -> None:
    with op.batch_alter_table("suppression") as batch:
        batch.add_column(sa.Column("corrected_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("corrected_by", sa.String(length=320), nullable=True))
    op.create_table(
        "suppression_corrections",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("suppression_id", sa.String(length=64), nullable=False),
        sa.Column("actor_email", sa.String(length=320), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("motive", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("result", sa.String(length=16), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_suppression_corrections")),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(sa.text(_REJECT))
        op.execute(sa.text(_TRIGGER))
        op.execute(sa.text(_TRUNCATE))


def downgrade() -> None:
    bind = op.get_bind()
    filas = bind.execute(sa.text("SELECT count(*) FROM suppression_corrections")).scalar_one()
    if filas:
        raise RuntimeError(
            "suppression_corrections tiene filas; el downgrade no borra la auditoría"
        )
    if bind.dialect.name == "postgresql":
        op.execute(
            sa.text(
                "DROP TRIGGER IF EXISTS suppression_corrections_no_truncate "
                "ON suppression_corrections"
            )
        )
        op.execute(
            sa.text(
                "DROP TRIGGER IF EXISTS suppression_corrections_no_write ON suppression_corrections"
            )
        )
        op.execute(sa.text("DROP FUNCTION IF EXISTS suppression_corrections_reject_write()"))
    op.drop_table("suppression_corrections")
    with op.batch_alter_table("suppression") as batch:
        batch.drop_column("corrected_by")
        batch.drop_column("corrected_at")

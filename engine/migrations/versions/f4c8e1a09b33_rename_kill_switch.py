"""renombra la clave kill_switch a sending_armed

Revision ID: f4c8e1a09b33
Revises: d7e2a91c4b08
Create Date: 2026-12-06 12:40:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4c8e1a09b33"
down_revision: str | None = "d7e2a91c4b08"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _booleano(value: object) -> bool:
    """Solo el booleano JSON true arma. Texto, número y null quedan en false."""
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
    return parsed is True


def _fila(clave: str) -> tuple[bool, object]:
    row = (
        op.get_bind()
        .execute(
            sa.text("SELECT value FROM settings_kv WHERE key = :clave"),
            {"clave": clave},
        )
        .first()
    )
    if row is None:
        return False, None
    return True, row[0]


def _mover(origen: str, destino: str) -> None:
    """Si solo está el origen, renombra y conserva el valor. Si están las dos, AND."""
    hay_origen, valor_origen = _fila(origen)
    if not hay_origen:
        return
    conn = op.get_bind()
    hay_destino, valor_destino = _fila(destino)
    if not hay_destino:
        conn.execute(
            sa.text("UPDATE settings_kv SET key = :destino WHERE key = :origen"),
            {"destino": destino, "origen": origen},
        )
        return
    conn.execute(sa.text("DELETE FROM settings_kv WHERE key = :clave"), {"clave": origen})
    conn.execute(
        sa.text("UPDATE settings_kv SET value = :valor WHERE key = :clave").bindparams(
            sa.bindparam("valor", type_=sa.JSON())
        ),
        {"valor": _booleano(valor_origen) and _booleano(valor_destino), "clave": destino},
    )


def upgrade() -> None:
    _mover("kill_switch", "sending_armed")


def downgrade() -> None:
    _mover("sending_armed", "kill_switch")

"""Purga cuerpos de mensajes viejos. No está en el scheduler: se corre a mano.

Vacía el cuerpo del mensaje en texto (body_text) y en HTML (body_html), que es el mismo contenido.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from db.models import Lead, Message, SendPause
from db.session import session_scope
from worker.persist import patch_fields

_DIAS = 90
_CLIENTES = frozenset({"pagado", "en_produccion", "en_revision_cliente", "entregado", "postventa"})


def _es_cliente(lead: Lead) -> bool:
    return lead.status in _CLIENTES or lead.paused_from in _CLIENTES


def _ultimo(messages: list[Message]) -> datetime | None:
    momentos = [item.sent_at or item.created_at for item in messages]
    if not momentos:
        return None
    return max(momentos)


def aplicar(session: Session, now: datetime, *, apply: bool = False) -> int:
    """Vacía el cuerpo en texto (body_text) y en HTML (body_html), que es el mismo contenido.

    Ocurre si el último mensaje del lead tiene más de 90 días.
    No toca leads cliente ni filas de supresión.
    """
    corte = now - timedelta(days=_DIAS)
    cambios = 0
    leads = list(session.scalars(select(Lead)).all())
    for lead in leads:
        if _es_cliente(lead):
            continue
        messages = list(session.scalars(select(Message).where(Message.lead_id == lead.id)).all())
        ultimo = _ultimo(messages)
        if ultimo is None or ultimo >= corte:
            continue
        for message in messages:
            vacio = not message.body_text and message.body_html is None
            pendiente = message.status == "queued"
            if vacio and not pendiente:
                continue
            cambios += 1
            if not apply:
                continue
            if pendiente:
                patch_fields(session, message, body_text="", body_html=None, status="blocked")
                continue
            message.body_text = ""
            message.body_html = None
    for pausa in session.scalars(select(SendPause).where(SendPause.raw_text != "")).all():
        if pausa.opened_at >= corte:
            continue
        cambios += 1
        if apply:
            pausa.raw_text = ""
    if cambios and apply:
        session.flush()
    return cambios


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Retención L1. No corre sola.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Escribe. Sin este flag solo cuenta.",
    )
    args = parser.parse_args(argv)
    with session_scope() as session:
        cambios = aplicar(session, datetime.now(UTC), apply=args.apply)
    modo = "aplicado" if args.apply else "conteo"
    print(f"retencion-l1 {modo}: {cambios}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

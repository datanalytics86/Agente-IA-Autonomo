"""Purga cuerpos de mensajes viejos. No está en el scheduler: se corre a mano."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from db.models import Lead, Message, Suppression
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


def aplicar(session: Session, now: datetime, *, dry_run: bool) -> int:
    """Vacía body_text si el último mensaje del lead tiene más de 90 días.

    No toca leads cliente. No borra supresiones: solo quita el texto extra.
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
            if dry_run:
                continue
            if pendiente:
                patch_fields(session, message, body_text="", body_html=None, status="blocked")
                continue
            message.body_text = ""
            message.body_html = None
    for row in session.scalars(select(Suppression)).all():
        if not row.detail:
            continue
        cambios += 1
        if not dry_run:
            row.detail = None
    if cambios and not dry_run:
        session.flush()
    return cambios


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Retención L1. No corre sola.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Solo cuenta qué cambiaría. No escribe.",
    )
    args = parser.parse_args(argv)
    with session_scope() as session:
        cambios = aplicar(session, datetime.now(UTC), dry_run=args.dry_run)
    modo = "dry-run" if args.dry_run else "aplicado"
    print(f"retencion-l1 {modo}: {cambios}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

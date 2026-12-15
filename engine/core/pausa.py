"""Pausa preventiva de un correo que no se pudo leer o aplicar. No es una baja."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from db.models import SendPause, Suppression, new_id, utcnow
from db.normalize import contact_hash

_TZ = ZoneInfo("America/Santiago")


def sumar_habiles(inicio: datetime, dias: int = 2) -> datetime:
    """Suma días lun-vie. El día de inicio no cuenta. Sin feriados."""
    local = inicio.astimezone(_TZ)
    dia = local.date()
    restantes = dias
    while restantes:
        dia += timedelta(days=1)
        if dia.weekday() < 5:
            restantes -= 1
    return datetime(dia.year, dia.month, dia.day, local.hour, local.minute, tzinfo=_TZ)


def bloquea(session: Session, lead: object) -> bool:
    correo = str(getattr(lead, "contact_email", None) or "").strip()
    lugar = str(getattr(lead, "place_id", None) or "").strip()
    claves = []
    if correo:
        claves.append(SendPause.email_hash == contact_hash("email", correo))
    if lugar:
        claves.append(SendPause.place_hash == contact_hash("lead", lugar))
    if not claves:
        return False
    stmt = select(SendPause.id).where(SendPause.status == "abierta", or_(*claves)).limit(1)
    return session.scalar(stmt) is not None


def abrir(
    session: Session,
    *,
    email: str,
    place_id: str,
    raw: str,
    now: datetime | None = None,
) -> SendPause:
    """Guarda el crudo para revisión. Un duplicado suma y no pisa el texto."""
    momento = now or utcnow()
    email_hash = contact_hash("email", email) if email.strip() else None
    place_hash = contact_hash("lead", place_id) if place_id.strip() else None
    stmt = select(SendPause).where(SendPause.status == "abierta")
    if email_hash:
        stmt = stmt.where(SendPause.email_hash == email_hash)
    if place_hash:
        stmt = stmt.where(SendPause.place_hash == place_hash)
    previa = session.scalar(stmt.limit(1))
    if previa is not None:
        previa.count = int(previa.count or 1) + 1
        previa.last_at = momento
        return previa
    fila = SendPause(
        id=new_id(),
        email_hash=email_hash,
        place_hash=place_hash,
        raw_text=(raw or "")[:4000],
        opened_at=momento,
        due_at=sumar_habiles(momento, 2),
        status="abierta",
        count=1,
        last_at=momento,
    )
    session.add(fila)
    session.flush()
    return fila


def vencer(session: Session, now: datetime) -> int:
    """Una pausa vencida pasa a supresión de worker. No borra la pausa."""
    stmt = select(SendPause).where(SendPause.status == "abierta", SendPause.due_at <= now)
    hechas = 0
    for fila in session.scalars(stmt).all():
        _a_baja(session, fila)
        hechas += 1
    return hechas


def levantar(session: Session, row_id: str, note: str) -> SendPause:
    texto = (note or "").strip()
    if not texto:
        raise ValueError("la nota es obligatoria")
    fila = session.get(SendPause, row_id)
    if fila is None or fila.status != "abierta":
        raise ValueError("la pausa no está abierta")
    fila.status = "levantada"
    fila.note = texto
    fila.last_at = utcnow()
    session.flush()
    return fila


def convertir(session: Session, row_id: str) -> SendPause:
    fila = session.get(SendPause, row_id)
    if fila is None or fila.status != "abierta":
        raise ValueError("la pausa no está abierta")
    _a_baja(session, fila)
    return fila


def _a_baja(session: Session, fila: SendPause) -> None:
    if fila.email_hash:
        _cerrar(session, "email", fila.email_hash)
    if fila.place_hash:
        _cerrar(session, "lead", fila.place_hash)
    fila.status = "baja"
    fila.last_at = utcnow()
    session.flush()


def _cerrar(session: Session, kind: str, value_hash: str) -> None:
    stmt = select(Suppression).where(
        Suppression.kind == kind,
        Suppression.value_hash == value_hash,
    )
    row = session.scalar(stmt)
    if row is None:
        session.add(
            Suppression(
                kind=kind,
                value_hash=value_hash,
                reason="baja",
                source="revision",
                origen="worker",
                count=1,
            )
        )
        return
    row.origen = "worker"
    row.reason = "baja"
    row.corrected_at = None
    row.corrected_by = None
    row.source = "revision"

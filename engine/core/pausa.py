"""Pausa preventiva de un correo que no se pudo leer o aplicar. No es una baja."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from db.models import SendPause, new_id, utcnow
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


def sanear(texto: str | None) -> str:
    """Postgres rechaza NUL dentro de un texto."""
    return (texto or "").replace("\x00", "")


def abrir(
    session: Session,
    *,
    email: str,
    place_id: str,
    raw: str,
    now: datetime | None = None,
    lead_id: str | None = None,
) -> SendPause:
    """Guarda el crudo para revisión. Un duplicado suma y no pisa el texto."""
    momento = now or utcnow()
    email_hash = contact_hash("email", email) if email.strip() else None
    place_hash = contact_hash("lead", place_id) if place_id.strip() else None
    previa = None
    if email_hash or place_hash:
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
        raw_text=sanear(raw)[:4000],
        lead_id=lead_id,
        opened_at=momento,
        due_at=sumar_habiles(momento, 2),
        status="abierta",
        count=1,
        last_at=momento,
    )
    session.add(fila)
    session.flush()
    return fila


def ids_vencidas(session: Session, now: datetime) -> list[str]:
    stmt = select(SendPause.id).where(SendPause.status == "abierta", SendPause.due_at <= now)
    return list(session.scalars(stmt).all())


def vencer_una(session: Session, row_id: str, now: datetime) -> bool:
    fila = session.get(SendPause, row_id)
    if fila is None or fila.status != "abierta" or not fila.lead_id or fila.due_at > now:
        return False
    _a_baja(session, fila, fila.lead_id)
    return True


def vencer(session: Session, now: datetime) -> int:
    """Una pausa con lead vencida pasa a la misma baja que un opt-out. No borra la fila."""
    hechas = 0
    for row_id in ids_vencidas(session, now):
        if vencer_una(session, row_id, now):
            hechas += 1
    return hechas


def levantar(
    session: Session,
    row_id: str,
    note: str,
    *,
    actor: str,
    now: datetime | None = None,
) -> SendPause:
    texto = (note or "").strip()
    if not texto:
        raise ValueError("la nota es obligatoria")
    fila = session.get(SendPause, row_id)
    if fila is None or fila.status != "abierta":
        raise ValueError("la pausa no está abierta")
    momento = now or utcnow()
    if fila.due_at <= momento:
        raise ValueError("la pausa está vencida")
    fila.status = "levantada"
    fila.note = texto
    fila.actor_email = actor
    fila.raw_text = ""
    fila.last_at = momento
    session.flush()
    return fila


def convertir(
    session: Session,
    row_id: str,
    lead_id: str | None = None,
    *,
    actor: str = "",
) -> SendPause:
    fila = session.get(SendPause, row_id)
    if fila is None or fila.status != "abierta":
        raise ValueError("la pausa no está abierta")
    elegido = (lead_id or fila.lead_id or "").strip()
    if not elegido:
        raise ValueError("falta el lead")
    _a_baja(session, fila, elegido)
    if actor:
        fila.actor_email = actor
        session.flush()
    return fila


def purgar_crudo(session: Session, now: datetime, *, dias: int = 90) -> int:
    """Vacía raw_text pasado el plazo. La fila queda."""
    corte = now - timedelta(days=dias)
    n = 0
    for fila in session.scalars(select(SendPause).where(SendPause.raw_text != "")).all():
        if fila.opened_at >= corte:
            continue
        n += 1
        fila.raw_text = ""
    if n:
        session.flush()
    return n


def borrar_crudo_de_lead(session: Session, lead: object) -> None:
    correo = str(getattr(lead, "contact_email", None) or "").strip()
    lugar = str(getattr(lead, "place_id", None) or "").strip()
    lead_id = str(getattr(lead, "id", None) or "").strip()
    claves = []
    if correo:
        claves.append(SendPause.email_hash == contact_hash("email", correo))
    if lugar:
        claves.append(SendPause.place_hash == contact_hash("lead", lugar))
    if lead_id:
        claves.append(SendPause.lead_id == lead_id)
    if not claves:
        return
    for fila in session.scalars(select(SendPause).where(or_(*claves))).all():
        fila.raw_text = ""
        fila.excerpt = ""
        fila.note = ""
    session.flush()


def _a_baja(session: Session, fila: SendPause, lead_id: str) -> None:
    from core.suppression import clean_opt_out_text, record_opt_out
    from db.models import Lead

    lead = session.get(Lead, lead_id)
    if lead is None:
        raise ValueError("el lead no existe")
    texto = sanear(fila.raw_text)
    record_opt_out(
        session,
        lead,
        channel="revision",
        reason="vencimiento_revision",
        text=texto,
    )
    fila.lead_id = lead.id
    fila.excerpt = clean_opt_out_text(texto) or ""
    fila.raw_text = ""
    fila.status = "baja"
    fila.last_at = utcnow()
    session.flush()

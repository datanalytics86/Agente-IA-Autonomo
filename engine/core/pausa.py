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
    if claves:
        stmt = select(SendPause.id).where(SendPause.status == "abierta", or_(*claves)).limit(1)
        if session.scalar(stmt) is not None:
            return True
    return _dominio_pausado(session, lead)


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
    group_id: str | None = None,
    crear: bool = True,
) -> SendPause | None:
    """Guarda el crudo para revisión. Un duplicado abierto suma y no pisa el texto."""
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
        if lead_id:
            stmt = stmt.where(SendPause.lead_id == lead_id)
        else:
            stmt = stmt.where(SendPause.lead_id.is_(None))
        previa = session.scalar(stmt.limit(1))
    if previa is not None:
        previa.count = int(previa.count or 1) + 1
        previa.last_at = momento
        return previa
    if not crear:
        return None
    fila = SendPause(
        id=new_id(),
        email_hash=email_hash,
        place_hash=place_hash,
        raw_text=sanear(raw)[:4000],
        lead_id=lead_id,
        group_id=group_id,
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
    if fila is None or fila.status != "abierta" or fila.due_at > now:
        return False
    if not fila.lead_id and not fila.email_hash:
        return False
    _aplicar_vencimiento(session, fila)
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
    grupo: bool = False,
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
    filas = [fila]
    if grupo and fila.group_id:
        stmt = select(SendPause).where(
            SendPause.group_id == fila.group_id,
            SendPause.status == "abierta",
        )
        filas = list(session.scalars(stmt).all())
    for item in filas:
        if item.due_at <= momento:
            continue
        item.status = "levantada"
        item.note = texto
        item.actor_email = actor
        item.raw_text = ""
        item.last_at = momento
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
    if not elegido and not fila.email_hash:
        raise ValueError("falta el lead")
    _aplicar_vencimiento(session, fila, elegido or None)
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


def baja_abierta_por_borrado(session: Session, lead: object) -> None:
    """Una pausa abierta del titular se cierra como baja antes de anonimizar."""
    from core.suppression import record_opt_out
    from db.models import Lead

    if not isinstance(lead, Lead):
        return
    filas = _pausas_abiertas_del_titular(session, lead)
    if not filas:
        return
    record_opt_out(session, lead, channel="revision", reason="borrar_datos", text="")
    for fila in filas:
        if _es_ajena(fila, lead) and fila.email_hash:
            _suprimir_hash(session, fila.email_hash, reason="borrar_datos")
        _cerrar_fila(fila, fila.raw_text or "")
    session.flush()


def _pausas_abiertas_del_titular(session: Session, lead: object) -> list[SendPause]:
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
        return []
    stmt = select(SendPause).where(SendPause.status == "abierta", or_(*claves))
    return list(session.scalars(stmt).all())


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


def _dominio_pausado(session: Session, lead: object) -> bool:
    from core.suppression import dominios_de_baja
    from db.models import Lead

    propios = set(dominios_de_baja(lead))
    if not propios:
        return False
    stmt = select(SendPause.lead_id).where(
        SendPause.status == "abierta",
        SendPause.lead_id.is_not(None),
    )
    vistos: set[str] = set()
    for lead_id in session.scalars(stmt).all():
        if not lead_id or lead_id in vistos:
            continue
        vistos.add(lead_id)
        titular = session.get(Lead, lead_id)
        if titular is not None and propios & set(dominios_de_baja(titular)):
            return True
    return False


def _hash_correo(lead: object) -> str | None:
    correo = str(getattr(lead, "contact_email", None) or "").strip()
    if not correo:
        return None
    return contact_hash("email", correo)


def _es_ajena(fila: SendPause, lead: object) -> bool:
    """Pausa de la dirección nueva: tiene lead solo para poder borrar el texto."""
    if not fila.email_hash or fila.place_hash:
        return False
    propio = _hash_correo(lead)
    return propio is None or fila.email_hash != propio


def _cerrar_fila(fila: SendPause, texto: str) -> None:
    from core.suppression import clean_opt_out_text

    fila.excerpt = clean_opt_out_text(texto) or ""
    fila.raw_text = ""
    fila.status = "baja"
    fila.last_at = utcnow()


def _suprimir_hash(
    session: Session, value_hash: str, *, reason: str = "vencimiento_revision"
) -> None:
    from db.models import Suppression

    stmt = select(Suppression).where(
        Suppression.kind == "email",
        Suppression.value_hash == value_hash,
    )
    row = session.scalar(stmt)
    if row is None:
        session.add(
            Suppression(
                kind="email",
                value_hash=value_hash,
                reason=reason,
                source="revision",
                origen="worker",
                count=1,
            )
        )
        return
    row.count = int(row.count or 1) + 1
    row.last_at = utcnow()
    origen = (row.origen or "").strip().lower()
    if origen != "worker" or row.corrected_at is not None:
        row.corrected_at = None
        row.corrected_by = None
        row.reason = "baja"
        row.source = "revision"
        row.origen = "worker"


def _aplicar_vencimiento(session: Session, fila: SendPause, lead_id: str | None = None) -> None:
    from db.models import Lead

    elegido = (lead_id or fila.lead_id or "").strip()
    if elegido:
        lead = session.get(Lead, elegido)
        if lead is None:
            raise ValueError("el lead no existe")
        if _es_ajena(fila, lead):
            _suprimir_hash(session, fila.email_hash or "")
            _cerrar_fila(fila, fila.raw_text or "")
            session.flush()
            return
        _a_baja(session, fila, elegido)
        return
    if fila.email_hash:
        _suprimir_hash(session, fila.email_hash)
        _cerrar_fila(fila, fila.raw_text or "")
        session.flush()
        return
    raise ValueError("falta el lead")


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

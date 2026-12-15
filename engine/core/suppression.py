"""Una sola lectura de la lista de supresión. No abre sockets."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.compliance import _EMAIL_RE, _PHONE_RE, _RUT_RE, is_opt_out
from core.config import ENGINE_DIR
from db.models import Approval, Artifact, Event, Lead, Message, Suppression
from db.normalize import contact_hash
from db.repositories import SuppressionRepository

logger = logging.getLogger("core.suppression")

_DETAIL_MAX = 500
_QUOTE_LINE = re.compile(r"(?i)(?:^el\b.+\bescribi[oó]\s*:|^on\b.+\bwrote\s*:)")
_GMAIL_OPEN = re.compile(r"(?i)^el\b")
_GMAIL_WROTE = re.compile(r"(?i)\bescribi[oó]\s*:")
_OUTLOOK_RULE = re.compile(r"^_{4,}$")
_OUTLOOK_HEADER = re.compile(r"(?i)^(de|enviado|para|asunto)\s*:")
_OUTLOOK_NEXT = re.compile(r"(?i)^(enviado|para|asunto)\s*:")
_NAME_WORD = (
    r"(?:sres\.|sra?\.|don|doña|equipo|"
    r"[A-ZÁÉÍÓÚÜÑ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ'’-]{0,40}\.?)"
)
_GREETING = re.compile(
    r"(?i)^(?:hola|estimad[oa]s?|"
    r"buen[oa]s?\s+d[ií]as|buen[oa]s?\s+tardes|buen[oa]s?\s+noches|"
    r"sres\.|se[nñ]ores|se[nñ]oras|se[nñ]ora|se[nñ]or|sra\.|sr\.|do[nñ]a|don)"
    r"(?-i:(?:\s+" + _NAME_WORD + r"){1,4})?"
    r"\s*(?:[,:.]\s*)?$"
)
_ORIGINAL = re.compile(r"(?i)^-{3,}\s*(?:mensaje original|original message)\s*-{3,}$")
_PHONE_SIG = re.compile(r"(?i)^(?:enviado desde mi|sent from my)\b")
_SIMPLE_CLOSE = re.compile(
    r"(?i)^(?:saludos(?:\s+cordiales)?|atentamente|cordialmente|"
    r"un saludo|muchas gracias|gracias)[.!]?$"
)
_MAIL_TLDS = ("com", "cl", "es", "com.ar", "co.uk", "com.mx")
SHARED_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "yahoo.com",
        "yahoo.es",
        "yahoo.com.ar",
        "yahoo.cl",
        "yahoo.com.mx",
        "yahoo.com.br",
        "ymail.com",
        "rocketmail.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "tutanota.com",
        "tuta.io",
        "zoho.com",
        "gmx.com",
        "gmx.net",
        "gmx.de",
        "mail.com",
        "yandex.com",
        "fastmail.com",
        "vtr.net",
        "chile.com",
        "latinmail.com",
        "uol.com.br",
        "bol.com.br",
        "web.de",
        "orange.fr",
        "telefonica.net",
        "gtdinternet.com",
        "terra.cl",
        "terra.com",
        "terra.es",
        "terra.com.br",
        "entelchile.net",
        "movistar.cl",
        "tie.cl",
        "manquehue.net",
        "ctcinternet.cl",
        "123.cl",
        "surnet.cl",
        "telsur.cl",
        "wixsite.com",
        "blogspot.com",
        "github.io",
        "wordpress.com",
        "netlify.app",
        "vercel.app",
        "sites.google.com",
        "uchile.cl",
        "uc.cl",
        "udp.cl",
        "pjud.cl",
        "puc.cl",
        "uahurtado.cl",
        "uft.cl",
        "ucsc.cl",
        "pucv.cl",
        "uv.cl",
        "uandes.cl",
        "ust.cl",
        "uautonoma.cl",
        "ucentral.cl",
        "umayor.cl",
        "uss.cl",
        "udla.cl",
        "ufrontera.cl",
        "utalca.cl",
        "ucn.cl",
        "uach.cl",
        "ubo.cl",
        "usach.cl",
        "udec.cl",
        "uai.cl",
        "unab.cl",
        "udd.cl",
        "hotmail.com.br",
        *(f"{name}.{tld}" for name in ("hotmail", "outlook", "live", "msn") for tld in _MAIL_TLDS),
    }
)


def normalize_host(value: str) -> str:
    """Host en minúsculas, IDNA, sin punto final y sin www. Un host ilegible da "".

    No quita mail., correo., email. ni webmail. Ese recorte lo hace la baja.
    """
    try:
        text = (value or "").strip()
        if not text:
            return ""
        if "@" in text and "://" not in text and not text.startswith("//"):
            text = text.rsplit("@", 1)[1].strip()
        if "://" not in text and not text.startswith("//"):
            text = "//" + text
        host = (urlsplit(text).hostname or "").strip().lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if not host:
            return ""
        return host.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        logger.warning("host ilegible de %s caracteres", len(value or ""))
        return ""


def _suffixes(host: str) -> list[str]:
    labels = [part for part in host.split(".") if part]
    return [".".join(labels[index:]) for index in range(max(len(labels) - 1, 0))]


def _blogspot_plataforma(host: str) -> bool:
    """blogspot.com, blogspot.<ccTLD> o blogspot.com.<cc> / blogspot.co.<cc>."""
    labels = [part for part in host.split(".") if part]
    if "blogspot" not in labels:
        return False
    rest = labels[labels.index("blogspot") + 1 :]
    if rest == ["com"] or (len(rest) == 1 and len(rest[0]) == 2):
        return True
    return len(rest) == 2 and rest[0] in {"com", "co"} and len(rest[1]) == 2


def is_shared_host(value: str) -> bool:
    """True si el host, o un sufijo con borde de label, es un dominio compartido."""
    host = normalize_host(value)
    if not host:
        return False
    if _blogspot_plataforma(host):
        return True
    return any(suffix in SHARED_DOMAINS for suffix in _suffixes(host))


_SHARED_HOSTING = ("wixsite.com", "github.io")


def _shared_hosting(host: str) -> bool:
    """wixsite, github.io o un Blogspot regional de verdad."""
    if _blogspot_plataforma(host):
        return True
    return any(host == base or host.endswith("." + base) for base in _SHARED_HOSTING)


def host_is_suppressed(session: Session, value: str) -> bool:
    """True si ese host o un dominio padre, con borde de label, está cerrado.

    Una fila de sufijo público (gob.cl) se ignora al leer. No se borra.
    """
    host = normalize_host(value)
    if not host or es_sufijo_publico(host):
        return False
    repo = SuppressionRepository(session)
    return any(
        not es_sufijo_publico(suffix) and repo.contains("domain", suffix)
        for suffix in _suffixes(host)
    )


def website_is_suppressed(session: Session, website: str) -> bool:
    """El sitio cierra la ficha. Un host compartido no hereda al padre."""
    host = normalize_host(website)
    if not host:
        return False
    if _shared_hosting(host):
        return SuppressionRepository(session).contains("domain", host)
    if is_shared_host(host):
        return False
    return host_is_suppressed(session, host)


def normalize_email(value: str) -> str:
    """Correo en minúsculas. El dominio queda sin punto final ni www."""
    text = value.strip().lower()
    if "@" not in text:
        return text
    local, domain = text.rsplit("@", 1)
    host = normalize_host(domain)
    if not host:
        return f"{local.strip()}@{domain.strip().rstrip('.')}"
    return f"{local.strip()}@{host}"


def is_suppressed(session: Session, lead: object) -> bool:
    """True si el lead, su correo o su estudio ya están en la lista o en pausa."""
    from core.pausa import bloquea

    if bloquea(session, lead):
        return True
    repo = SuppressionRepository(session)
    email = normalize_email(str(getattr(lead, "contact_email", None) or ""))
    if email and repo.contains("email", email):
        return True
    if "@" in email and host_is_suppressed(session, email.split("@", 1)[1]):
        return True
    website = getattr(lead, "website_url", None)
    if website and website_is_suppressed(session, str(website)):
        return True
    instagram = getattr(lead, "instagram_handle", None)
    if instagram and repo.contains("instagram", str(instagram)):
        return True
    linkedin = getattr(lead, "linkedin_url", None)
    if linkedin and repo.contains("linkedin", str(linkedin)):
        return True
    phone = getattr(lead, "phone_public", None)
    if phone and repo.contains("phone", str(phone)):
        return True
    for raw in (getattr(lead, "place_id", None), getattr(lead, "id", None)):
        key = str(raw or "").strip()
        if key and repo.contains("lead", key):
            return True
    return False


def _outlook_header(lines: list[str], index: int, stripped: str) -> bool:
    if _OUTLOOK_RULE.match(stripped):
        return True
    if not _OUTLOOK_HEADER.match(stripped):
        return False
    if "@" in stripped or "<" in stripped:
        return True
    if not stripped.lower().startswith("de"):
        return False
    for nxt in lines[index + 1 : index + 6]:
        text = nxt.strip()
        if not text:
            continue
        return _OUTLOOK_NEXT.match(text) is not None
    return False


def _cuts_quote(lines: list[str], index: int, stripped: str) -> bool:
    if stripped.startswith(">") or _QUOTE_LINE.search(stripped):
        return True
    if _outlook_header(lines, index, stripped):
        return True
    if _ORIGINAL.match(stripped) or _PHONE_SIG.search(stripped):
        return True
    nxt = lines[index + 1].strip() if index + 1 < len(lines) else ""
    return bool(_GMAIL_OPEN.match(stripped) and _GMAIL_WROTE.search(nxt))


def clean_opt_out_text(text: str | None) -> str | None:
    """Primer párrafo de la baja, sin cita, firma, teléfono ni RUT."""
    if not text:
        return None
    text = text[:20_000]
    lines = text.splitlines()
    kept: list[str] = []
    saludo: str | None = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            if kept:
                break
            continue
        if line.startswith("-- ") or stripped == "--":
            break
        if _cuts_quote(lines, index, stripped):
            break
        if _SIMPLE_CLOSE.match(stripped) and kept:
            break
        if _GREETING.match(stripped) and not kept and not is_opt_out(stripped):
            saludo = saludo or line
            continue
        kept.append(line)
        if len(kept) >= 5:
            break
    body = "\n".join(kept) or (saludo or "")
    body = _EMAIL_RE.sub("[correo]", body)
    body = _PHONE_RE.sub("[teléfono]", body)
    body = _RUT_RE.sub("[rut]", body)
    body = body.strip()
    if not body:
        return None
    return body[:_DETAIL_MAX]


_MOTIVOS_CORREGIBLES = frozenset({"erroroperador", "duplicado", "prueba"})


def normalizar_motivo(reason: str) -> str:
    """Minúsculas, sin tildes, y guion, guion bajo y espacio son lo mismo."""
    from db.normalize import normalize_business

    plano = normalize_business(reason or "")
    return "".join(char for char in plano if char not in "-_ ")


def motivo_es_corregible(reason: str) -> bool:
    """Solo error_operador, duplicado y prueba. El resto es una baja."""
    return normalizar_motivo(reason) in _MOTIVOS_CORREGIBLES


def relacion_impide_correccion(session: Session, row: Suppression) -> bool:
    """True si hay rastro del titular o no se puede ligar la fila. Fail-closed."""
    if (row.source or "").strip().lower() == "web":
        return True
    leads = _leads_ligados(session, row)
    if not leads:
        return True
    ids = [lead.id for lead in leads]
    entrante = session.scalar(
        select(Message.id).where(Message.lead_id.in_(ids), Message.direction == "in").limit(1)
    )
    if entrante is not None:
        return True
    from db.models import LeadEvent

    evento = session.scalar(
        select(Event.id).where(Event.lead_id.in_(ids), Event.message == "baja solicitada").limit(1)
    )
    if evento is not None:
        return True
    estado = session.scalar(
        select(LeadEvent.id)
        .where(LeadEvent.lead_id.in_(ids), LeadEvent.reason == "baja solicitada")
        .limit(1)
    )
    return estado is not None


def _coincide(lead: Lead, kind: str, digest: str) -> bool:
    if kind == "email" and lead.contact_email:
        return contact_hash("email", lead.contact_email) == digest
    if kind == "phone" and lead.phone_public:
        return contact_hash("phone", lead.phone_public) == digest
    if kind == "instagram" and lead.instagram_handle:
        return contact_hash("instagram", lead.instagram_handle) == digest
    if kind == "linkedin" and lead.linkedin_url:
        return contact_hash("linkedin", lead.linkedin_url) == digest
    if kind == "lead":
        if lead.place_id and contact_hash("lead", lead.place_id) == digest:
            return True
        return contact_hash("lead", lead.id) == digest
    if kind == "domain":
        email = lead.contact_email or ""
        if "@" in email and contact_hash("domain", email.split("@", 1)[1]) == digest:
            return True
        if lead.website_url:
            host = normalize_host(lead.website_url)
            if host and contact_hash("domain", host) == digest:
                return True
    return False


def _leads_ligados(session: Session, row: Suppression) -> list[Lead]:
    return [
        lead
        for lead in session.scalars(select(Lead)).all()
        if _coincide(lead, row.kind, row.value_hash)
    ]


def _store(
    repo: SuppressionRepository,
    kind: str,
    value: str,
    *,
    channel: str,
    reason: str,
    detail: str | None,
    keep_text: bool,
) -> Suppression:
    """La primera baja fija source, extracto y fecha. La siguiente solo cuenta.

    Una baja nueva sobre una fila corregida o creada por el operador la reactiva
    y deja el origen del titular, para que no se pueda corregir.
    """
    before = repo.find(kind, value, lock=True)
    row = repo.add(kind, value, reason=reason, source=channel)
    if before is None and not (row.origen or "").strip():
        row.count = 1
        row.last_at = row.created_at
        row.origen = "worker"
        if keep_text and detail is not None:
            row.detail = detail
        return row
    row.count = int(row.count or 1) + 1
    row.last_at = datetime.now(UTC)
    origen = (row.origen or "").strip().lower()
    if origen != "worker" or row.corrected_at is not None:
        row.corrected_at = None
        row.corrected_by = None
        row.reason = "baja"
        row.source = channel
        row.origen = "worker"
        if keep_text and detail is not None:
            row.detail = detail
    return row


_PUBLIC_SUFFIXES = (
    "gob.cl",
    "gov.cl",
    "mil.cl",
    "co.cl",
    "com.cl",
    "com.ar",
    "gob.ar",
    "com.mx",
    "gob.mx",
    "com.br",
    "gov.br",
    "co.uk",
    "gov.uk",
    "ac.uk",
    "org.uk",
    "com.au",
    "co.nz",
    "gob.pe",
    "gub.uy",
    "go.cr",
    "sa.cr",
    "law.pe",
)


_SECOND_LEVEL = frozenset(
    {"com", "co", "net", "org", "gob", "gov", "edu", "ac", "mil", "nom", "or", "ne", "adv"}
)
_PREFIJOS_CORREO = ("mail.", "correo.", "email.", "webmail.")


_ORGANISMOS = (
    "gob.cl",
    "gov.cl",
    "mil.cl",
    "gob.ar",
    "gob.mx",
    "gov.br",
    "gob.pe",
    "gub.uy",
    "go.cr",
    "sa.cr",
    "pjud.cl",
)


_PREVIOS_AL_ENVIO = frozenset(
    {"nuevo", "diagnosticado", "landing", "video", "pitch_listo", "revision"}
)


def retirar_organismo(session: Session, lead: Lead) -> bool:
    """Saca al organismo de la cola antes del envío. No crea supresión ni borra filas."""
    if lead.status not in _PREVIOS_AL_ENVIO:
        return False
    if not es_organismo_publico(lead.contact_email, lead.website_url):
        return False
    from core.states import transition

    transition(session, lead, "perdido", actor="sistema", reason="organismo público")
    return True


def es_organismo_publico(email: str | None = "", website: str | None = "") -> bool:
    """True si el sitio o el correo es de un organismo público. No es una baja."""
    hosts: list[str] = []
    if email and "@" in str(email):
        hosts.append(normalize_host(str(email)))
    if website:
        hosts.append(normalize_host(str(website)))
    for host in hosts:
        if not host:
            continue
        for suffix in _ORGANISMOS:
            if host == suffix or host.endswith("." + suffix):
                return True
    return False


def es_sufijo_publico(host: str) -> bool:
    labels = [part for part in host.split(".") if part]
    if len(labels) < 2 or host in _PUBLIC_SUFFIXES:
        return True
    return len(labels) == 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL


def _sin_prefijo_de_correo(host: str) -> str:
    """Quita el prefijo de buzón solo si queda un host, no un sufijo público."""
    current = host
    while current.startswith(_PREFIJOS_CORREO):
        rest = current.split(".", 1)[1]
        if es_sufijo_publico(rest):
            break
        current = rest
    return current


def _dominio_de_sitio(site: str, mail_host: str) -> str:
    """Host del sitio a cerrar. Vacío si no corresponde guardarlo."""
    if not site:
        return ""
    if _shared_hosting(site):
        bare_mail = _sin_prefijo_de_correo(mail_host) if mail_host else ""
        if site in {mail_host, bare_mail}:
            return ""
        return site
    bare_mail = _sin_prefijo_de_correo(mail_host) if mail_host else ""
    bare_site = _sin_prefijo_de_correo(site)
    if not bare_site or bare_site in {mail_host, bare_mail}:
        return ""
    if is_shared_host(bare_site) or es_sufijo_publico(bare_site):
        return ""
    return bare_site


def _dominio_de_envio() -> str:
    """Host de outreach_from. Un compartido no se trata como dominio propio."""
    from core.config import get_settings

    texto = str(get_settings().outreach_from or "").strip()
    if "<" in texto and ">" in texto:
        texto = texto.split("<", 1)[1].split(">", 1)[0].strip()
    if "@" not in texto or any(char.isspace() for char in texto):
        return ""
    host = normalize_host(texto.split("@", 1)[1])
    if not host or is_shared_host(host):
        return ""
    return host


def _es_dominio_propio(host: str) -> bool:
    """El dominio de envío y sus subdominios no se cierran con una baja."""
    dominio = _dominio_de_envio()
    if not dominio:
        return False
    actual = normalize_host(host)
    return actual == dominio or actual.endswith("." + dominio)


def dominios_de_baja(lead: object) -> list[str]:
    """Dominios que cerraría una baja de este lead. Un compartido no entra.

    El dominio de outreach_from y sus subdominios se tratan como compartidos.
    """
    email = normalize_email(str(getattr(lead, "contact_email", None) or ""))
    host = normalize_host(email.split("@", 1)[1]) if "@" in email else ""
    dominios: list[str] = []
    if host and not is_shared_host(host):
        host = _sin_prefijo_de_correo(host)
        if host and not es_sufijo_publico(host) and not _es_dominio_propio(host):
            dominios.append(host)
    site = _dominio_de_sitio(
        normalize_host(str(getattr(lead, "website_url", None) or "")),
        host,
    )
    if site and site not in dominios and not _es_dominio_propio(site):
        dominios.append(site)
    return dominios


def _es_bloqueo(exc: BaseException) -> bool:
    texto = f"{type(exc).__name__} {exc}".lower()
    return "deadlock" in texto or "serialization" in texto or "40p01" in texto or "40001" in texto


def _clave_de_lock(kind: str, value: str) -> str:
    from db.normalize import normalize_contact

    try:
        return normalize_contact(kind, value)
    except ValueError:
        return value.strip().lower()


def record_opt_out(
    session: Session,
    lead: Lead,
    *,
    channel: str,
    reason: str,
    text: str | None = None,
    verbatim: bool = False,
    extra_email: str | None = None,
) -> list[Suppression]:
    """Cierra el correo y el estudio. Un dominio compartido no se cierra.

    Los locks van en orden fijo. Un deadlock se reintenta hasta tres veces.
    """
    ultimo: BaseException | None = None
    for _ in range(3):
        try:
            with session.begin_nested():
                return _grabar_baja(
                    session,
                    lead,
                    channel=channel,
                    reason=reason,
                    text=text,
                    verbatim=verbatim,
                    extra_email=extra_email,
                )
        except Exception as exc:
            ultimo = exc
            if not _es_bloqueo(exc):
                raise
    assert ultimo is not None
    raise ultimo


def _grabar_baja(
    session: Session,
    lead: Lead,
    *,
    channel: str,
    reason: str,
    text: str | None,
    verbatim: bool,
    extra_email: str | None = None,
) -> list[Suppression]:
    repo = SuppressionRepository(session)
    if verbatim:
        detail = (text or "")[:_DETAIL_MAX] or None
    else:
        detail = clean_opt_out_text(text)
    email = normalize_email(lead.contact_email or "")
    objetivos: list[tuple[str, str, str | None, bool]] = []
    if email:
        objetivos.append(("email", email, detail, True))
    place_id = (lead.place_id or "").strip() or lead.id
    if place_id:
        objetivos.append(("lead", place_id, None, False))
    host = normalize_host(email.split("@", 1)[1]) if "@" in email else ""
    if host and is_shared_host(host):
        place = (lead.place_id or "").strip()
        vistos = {email}
        if place:
            siblings = session.scalars(select(Lead).where(Lead.place_id == place)).all()
            for other in siblings:
                other_email = normalize_email(other.contact_email or "")
                if not other_email or other_email in vistos:
                    continue
                vistos.add(other_email)
                objetivos.append(("email", other_email, None, False))
    for dominio in dominios_de_baja(lead):
        objetivos.append(("domain", dominio, None, False))
    ajeno = normalize_email(extra_email or "")
    if ajeno and "@" in ajeno and ajeno != email:
        objetivos.append(("email", ajeno, None, False))
    objetivos.sort(key=lambda item: (item[0], _clave_de_lock(item[0], item[1])))
    return [
        _store(
            repo,
            kind,
            value,
            channel=channel,
            reason=reason,
            detail=texto,
            keep_text=keep,
        )
        for kind, value, texto, keep in objetivos
    ]


def _artifact_root() -> Path:
    """El mismo directorio que output_dir: AGENCY_OUTPUT_DIR o engine/output."""
    raw = os.environ.get("AGENCY_OUTPUT_DIR")
    return (Path(raw) if raw else ENGINE_DIR / "output").resolve()


def _inside(path: Path, root: Path) -> bool:
    return path.is_file() and root in path.parents


def _unlink_artifact(stored: str) -> None:
    root = _artifact_root()
    raw = Path(stored)
    try:
        if raw.is_absolute():
            resolved = raw.resolve()
        else:
            from_engine = (ENGINE_DIR / raw).resolve()
            resolved = from_engine if _inside(from_engine, root) else (root / raw).resolve()
        if _inside(resolved, root):
            resolved.unlink()
    except (OSError, RuntimeError, ValueError):
        logger.warning("no se pudo borrar el archivo de un artifact")


def erase_personal_data(session: Session, lead: Lead) -> None:
    """Borra el detalle personal. La fila de supresión, por hash, queda.

    Si hay una pausa abierta, primero la cierra como baja. Misma transacción.
    """
    from core.pausa import baja_abierta_por_borrado

    baja_abierta_por_borrado(session, lead)
    email = normalize_email(lead.contact_email or "")
    if email:
        digest = contact_hash("email", email)
        row = session.scalar(
            select(Suppression).where(
                Suppression.kind == "email",
                Suppression.value_hash == digest,
            )
        )
        if row is not None:
            row.detail = None
    from core.pausa import borrar_crudo_de_lead

    borrar_crudo_de_lead(session, lead)
    for message in session.scalars(select(Message).where(Message.lead_id == lead.id)):
        message.body_text = ""
        message.body_html = None
        message.subject = None
        message.check_result = None
    for event in session.scalars(select(Event).where(Event.lead_id == lead.id)):
        event.meta = None
        event.message = ""
    for approval in session.scalars(select(Approval).where(Approval.lead_id == lead.id)):
        approval.payload = {}
        approval.decision_note = None
    for artifact in session.scalars(select(Artifact).where(Artifact.lead_id == lead.id)):
        if artifact.path:
            _unlink_artifact(artifact.path)
        artifact.meta = None
        artifact.path = ""
    lead.business = "anonimizado"
    lead.contact_email = None
    lead.contact_email_source_url = None
    lead.instagram_handle = None
    lead.linkedin_url = None
    lead.phone_public = None
    lead.address_public = None
    lead.consent = None
    lead.diagnosis = None
    lead.website_audit = None
    lead.anonymized_at = datetime.now(UTC)
    session.flush()

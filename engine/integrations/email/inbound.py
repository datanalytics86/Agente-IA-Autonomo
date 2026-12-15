"""IMAP del buzón de outreach. La conexión ocurre dentro de `poll`, no al construir."""

from __future__ import annotations

import imaplib
import logging
from email import message_from_bytes
from email import policy as email_policy
from typing import Protocol

from core.config import Settings
from integrations.email.base import InboundMail
from integrations.errors import ProviderRequestError

logger = logging.getLogger("inbound")


class ImapClient(Protocol):
    def search_unseen(self) -> list[bytes]: ...

    def fetch(self, uid: bytes) -> bytes: ...

    def mark_seen(self, uid: bytes) -> None: ...

    def logout(self) -> None: ...


class StdlibImapClient:
    def __init__(self, settings: Settings) -> None:
        self._client = imaplib.IMAP4_SSL(settings.outreach_imap_host, settings.outreach_imap_port)
        self._client.login(settings.outreach_imap_user, settings.outreach_imap_password)
        self._client.select("INBOX")
        bruto = getattr(self._client, "untagged_responses", {}).get("UIDVALIDITY", [b""])
        ultimo = bruto[-1] if bruto else b""
        self.uidvalidity = ultimo.decode() if isinstance(ultimo, bytes) else str(ultimo or "")

    def search_unseen(self) -> list[bytes]:
        status, data = self._client.uid("SEARCH", None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return []
        return data[0].split()

    def fetch(self, uid: bytes) -> bytes:
        token = uid.decode() if isinstance(uid, bytes) else str(uid)
        status, data = self._client.uid("FETCH", token, "(BODY.PEEK[])")
        if status != "OK" or not data:
            raise ProviderRequestError("imap no devolvió el mensaje")
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1]
        raise ProviderRequestError("imap no devolvió el mensaje")

    def mark_seen(self, uid: bytes) -> None:
        token = uid.decode() if isinstance(uid, bytes) else str(uid)
        status, _data = self._client.uid("STORE", token, "+FLAGS", "\\Seen")
        if status != "OK":
            raise ProviderRequestError("imap no marcó el mensaje")

    def logout(self) -> None:
        try:
            self._client.logout()
        except imaplib.IMAP4.error:
            return


_CHARSETS_LATIN = {"unknown-8bit", "x-unknown", "x-mac-roman", "cp-850", "cp850"}


def _decodificar(part: object) -> str:
    contenido = getattr(part, "get_content", None)
    try:
        if not callable(contenido):
            return ""
        payload = contenido()
        return payload if isinstance(payload, str) else str(payload)
    except (LookupError, UnicodeError):
        crudo = b""
        decoder = getattr(part, "get_payload", None)
        if callable(decoder):
            sacado = decoder(decode=True)
            if isinstance(sacado, bytes):
                crudo = sacado
        charset = ""
        lector = getattr(part, "get_content_charset", None)
        if callable(lector):
            charset = str(lector() or "").lower().strip()
        if charset in {"cp-850", "cp850"}:
            try:
                return crudo.decode("cp850")
            except LookupError:
                return crudo.decode("latin-1", errors="replace")
        if charset == "x-mac-roman":
            try:
                return crudo.decode("mac_roman")
            except LookupError:
                return crudo.decode("latin-1", errors="replace")
        if charset in _CHARSETS_LATIN or charset:
            return crudo.decode("utf-8", errors="replace")
        return crudo.decode("latin-1", errors="replace")


def parse_rfc822(raw: bytes) -> InboundMail:
    message = message_from_bytes(raw, policy=email_policy.default)
    text = ""
    fallo = False
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and not part.get_content_disposition():
                try:
                    text = _decodificar(part)
                except (LookupError, UnicodeError, ValueError):
                    fallo = True
                    text = ""
                break
    else:
        try:
            text = _decodificar(message)
        except (LookupError, UnicodeError, ValueError):
            fallo = True
            text = ""
    limpio = text.strip()
    ilegible = fallo or not limpio
    from_addr = str(message["From"] or "")
    crudo = ""
    if ilegible or "@" not in from_addr:
        crudo = raw.decode("latin-1", errors="replace")[:4000]
    return InboundMail(
        message_id=str(message["Message-ID"] or ""),
        from_addr=from_addr,
        to_addr=str(message["To"] or ""),
        subject=str(message["Subject"] or ""),
        text=limpio,
        in_reply_to=str(message["In-Reply-To"]) if message["In-Reply-To"] else None,
        references=str(message["References"] or ""),
        ilegible=ilegible and not limpio,
        raw_text=crudo,
        sent_on=str(message["Date"] or ""),
    )


class ImapPoller:
    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: object | None = None,
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory or StdlibImapClient
        self.connects = 0
        self.uidvalidity = ""
        self.revisar: list[str] = []
        self.sin_ack: set[str] = set()

    def poll(self) -> list[InboundMail]:
        if self.settings.dry_run or self.settings.app_mode != "prod":
            return []
        self.connects += 1
        self.revisar = []
        self.sin_ack = set()
        client = self._client_factory(self.settings)
        try:
            self.uidvalidity = str(getattr(client, "uidvalidity", "") or "")
            found: list[InboundMail] = []
            for uid in client.search_unseen():
                token = uid.decode() if isinstance(uid, bytes) else str(uid)
                try:
                    crudo = client.fetch(uid)
                except (imaplib.IMAP4.error, ProviderRequestError, OSError, ConnectionError):
                    self.revisar = []
                    raise
                try:
                    parsed = parse_rfc822(crudo)
                except Exception as exc:
                    if isinstance(exc, (imaplib.IMAP4.error, ProviderRequestError, OSError)):
                        self.revisar = []
                        raise
                    logger.error("imap no leyó uid=%s error=%s", token[:64], type(exc).__name__)
                    found.append(
                        InboundMail(
                            message_id="",
                            from_addr="",
                            to_addr="",
                            subject="",
                            text="",
                            uid=token,
                            ilegible=True,
                            raw_text=token,
                        )
                    )
                    continue
                found.append(parsed.model_copy(update={"uid": token}))
            return found
        finally:
            client.logout()

    def acknowledge(self, uids: list[str]) -> None:
        """Marca \\Seen después del commit. No marca si cambió UIDVALIDITY.

        Un correo malformado solo se marca si quedó en la lista de revisión.
        """
        if self.settings.dry_run or self.settings.app_mode != "prod":
            return
        pendientes = [uid for uid in uids if uid not in self.sin_ack]
        for uid in self.revisar:
            if uid not in pendientes and uid not in self.sin_ack:
                pendientes.append(uid)
        if not pendientes:
            return
        client = self._client_factory(self.settings)
        try:
            vigente = str(getattr(client, "uidvalidity", "") or "")
            if not self.uidvalidity or vigente != self.uidvalidity:
                return
            for uid in pendientes:
                client.mark_seen(uid.encode())
        finally:
            client.logout()

    def excluir_ack(self, uid: str) -> None:
        if uid:
            self.sin_ack.add(uid)


class FakeInbound:
    def __init__(self) -> None:
        self.queued: list[InboundMail] = []

    def enqueue(self, mail: InboundMail) -> None:
        self.queued.append(mail)

    def poll(self) -> list[InboundMail]:
        found = list(self.queued)
        self.queued.clear()
        return found

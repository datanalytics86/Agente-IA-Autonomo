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


def parse_rfc822(raw: bytes) -> InboundMail:
    message = message_from_bytes(raw, policy=email_policy.default)
    text = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and not part.get_content_disposition():
                payload = part.get_content()
                text = payload if isinstance(payload, str) else str(payload)
                break
    else:
        payload = message.get_content()
        text = payload if isinstance(payload, str) else str(payload)
    return InboundMail(
        message_id=str(message["Message-ID"] or ""),
        from_addr=str(message["From"] or ""),
        to_addr=str(message["To"] or ""),
        subject=str(message["Subject"] or ""),
        text=text.strip(),
        in_reply_to=str(message["In-Reply-To"]) if message["In-Reply-To"] else None,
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

    def poll(self) -> list[InboundMail]:
        if self.settings.dry_run or self.settings.app_mode != "prod":
            return []
        self.connects += 1
        self.revisar = []
        client = self._client_factory(self.settings)
        try:
            self.uidvalidity = str(getattr(client, "uidvalidity", "") or "")
            found: list[InboundMail] = []
            for uid in client.search_unseen():
                token = uid.decode() if isinstance(uid, bytes) else str(uid)
                try:
                    parsed = parse_rfc822(client.fetch(uid))
                except Exception as exc:
                    logger.error("imap no leyó uid=%s error=%s", token[:64], type(exc).__name__)
                    self.revisar.append(token)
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
        pendientes = list(uids)
        for uid in self.revisar:
            if uid not in pendientes:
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


class FakeInbound:
    def __init__(self) -> None:
        self.queued: list[InboundMail] = []

    def enqueue(self, mail: InboundMail) -> None:
        self.queued.append(mail)

    def poll(self) -> list[InboundMail]:
        found = list(self.queued)
        self.queued.clear()
        return found

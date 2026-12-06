"""WhatsApp Cloud API client (Service Contracts sections 4 and 6), checked against Meta's docs 5 Dec:

- POST /{version}/{phone_number_id}/messages; `to` with "+" and country code (docs recommend it).
- template: {"type":"template","template":{"name","language":{"code"},"components":[{"type":"body",
  "parameters":[{"type":"text","text":...}]}]}}; text: {"type":"text","text":{"body"}};
  audio: {"type":"audio","audio":{"id": <media id>, "voice": true}} (voice = OGG/OPUS, mono).
- media upload: POST /{version}/{phone_number_id}/media, multipart messaging_product + file.
- success: messages[0].id = wamid ("accepted", not "delivered").
- error 131047 = more than 24 h since the customer last wrote -> Refused("no_window").
- handle errors by `code`, not by title (error-codes page).

Idempotency: every send has a key. messages/{key} is created first (atomic create); a second
send with the same key returns Duplicate(wamid) and never calls Meta again. The token comes
from Secret Manager on first use and is never logged or returned.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
from google.api_core import exceptions as gexc

from app.config import Settings, settings as default_settings
from app.results import Duplicate, Ok, RateLimited, Refused, Unavailable

log = logging.getLogger("bolkhata.notifier")
GRAPH = "https://graph.facebook.com"
NO_WINDOW_CODES = {131047}
RATE_CODES = {4, 80007, 130429, 131048, 131056}

Transport = Callable[[str, str, dict[str, Any]], Awaitable[httpx.Response]]   # (method, url, kwargs)


@dataclass(frozen=True)
class Sent:
    wamid: str


def secret_env_name(name: str) -> str:
    """Secret `wa-app-secret` -> env var `WA_APP_SECRET` (a Cloud Run secret reference)."""
    return name.upper().replace("-", "_")


def secret_reader(project: str) -> Callable[[str], Awaitable[str | None]]:
    """Secret value, whitespace and newlines stripped; None when it does not exist.

    On Cloud Run the secret arrives as a secret reference in an env var (`--update-secrets`);
    locally it is read from Secret Manager (latest enabled version). Values are never logged."""
    cache: dict[str, str | None] = {}

    async def read(name: str) -> str | None:
        import asyncio
        import os
        if name in cache:
            return cache[name]
        env = os.environ.get(secret_env_name(name))
        if env is not None:
            cache[name] = "".join(env.split()) or None
            return cache[name]
        from google.cloud import secretmanager

        def _get():
            sm = secretmanager.SecretManagerServiceClient()
            try:
                r = sm.access_secret_version(name=f"projects/{project}/secrets/{name}/versions/latest")
            except (gexc.NotFound, gexc.PermissionDenied):
                return None
            return "".join(r.payload.data.decode("utf-8").split()) or None
        cache[name] = await asyncio.to_thread(_get)
        return cache[name]
    return read


def httpx_transport(client: httpx.AsyncClient | None = None) -> Transport:
    c = client or httpx.AsyncClient(timeout=10)

    async def call(method: str, url: str, kwargs: dict[str, Any]) -> httpx.Response:
        return await c.request(method, url, **kwargs)
    return call


def e164(phone: str) -> str:
    p = "".join(ch for ch in (phone or "") if ch.isdigit() or ch == "+")
    return p if p.startswith("+") else f"+{p}"


class WhatsApp:
    def __init__(self, db, cfg: Settings = default_settings, transport: Transport | None = None,
                 secrets: Callable[[str], Awaitable[str | None]] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.db = db
        self.cfg = cfg
        self.transport = transport or httpx_transport()
        self.secrets = secrets or secret_reader(cfg.project)
        self.now = now
        self._token: str | None = None

    async def _auth(self) -> dict[str, str] | None:
        if self._token is None:
            self._token = await self.secrets(self.cfg.secret_wa_token)
        return {"Authorization": f"Bearer {self._token}"} if self._token else None

    def _url(self, path: str) -> str:
        return f"{GRAPH}/{self.cfg.wa_graph_version}/{self.cfg.wa_phone_number_id}/{path}"

    # ---------------------------------------------------------------- sends
    async def send_template(self, to: str, template: str, params: list[str], key: str, meta: dict | None = None):
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": e164(to), "type": "template",
                "template": {"name": template, "language": {"code": self.cfg.wa_template_lang},
                             "components": [{"type": "body", "parameters": [
                                 {"type": "text", "text": str(p)} for p in params]}]}}
        return await self._send(key, body, {"kind": "template", "template": template, **(meta or {})})

    async def send_text(self, to: str, text: str, key: str, meta: dict | None = None):
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": e164(to), "type": "text",
                "text": {"body": text, "preview_url": True}}
        return await self._send(key, body, {"kind": "text", **(meta or {})})

    async def send_buttons(self, to: str, text: str, buttons: list[tuple[str, str]], key: str,
                           meta: dict | None = None):
        """Interactive reply buttons (service window only). Meta: max 3 buttons, title <= 20 chars,
        id <= 256 chars, body <= 1024 chars (interactive-reply-buttons-messages)."""
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": e164(to),
                "type": "interactive", "interactive": {
                    "type": "button", "body": {"text": text[:1024]},
                    "action": {"buttons": [{"type": "reply", "reply": {"id": i[:256], "title": t[:20]}}
                                           for i, t in buttons[:3]]}}}
        return await self._send(key, body, {"kind": "buttons", **(meta or {})})

    async def send_list(self, to: str, text: str, button: str, rows: list[tuple[str, str, str]], key: str,
                        meta: dict | None = None):
        """Interactive list (service window only). Meta: button <= 20, row id <= 200, title <= 24,
        description <= 72, at most 10 rows (interactive-list-messages)."""
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": e164(to),
                "type": "interactive", "interactive": {
                    "type": "list", "body": {"text": text[:4096]},
                    "action": {"button": button[:20], "sections": [{"title": "Entries", "rows": [
                        {"id": i[:200], "title": t[:24], "description": d[:72]} for i, t, d in rows[:10]]}]}}}
        return await self._send(key, body, {"kind": "list", **(meta or {})})

    async def send_cta(self, to: str, text: str, label: str, url: str, key: str, meta: dict | None = None):
        """Interactive CTA URL button (service window only). Meta: display_text <= 20 chars
        (interactive-cta-url-messages); one URL button, no reply buttons in the same message."""
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": e164(to),
                "type": "interactive", "interactive": {
                    "type": "cta_url", "body": {"text": text[:1024]},
                    "action": {"name": "cta_url", "parameters": {"display_text": label[:20], "url": url}}}}
        return await self._send(key, body, {"kind": "cta", **(meta or {})})

    async def send_audio(self, to: str, data: bytes, mime: str, key: str, meta: dict | None = None):
        """Voice note: OGG/OPUS mono only (Meta's media page). Other containers -> Refused."""
        if mime.split(";")[0] != "audio/ogg":
            return Refused("audio_format")
        claimed = await self._claim(key, {"kind": "audio", **(meta or {}), "to": e164(to)})
        if not isinstance(claimed, Ok):
            return claimed
        auth = await self._auth()
        if auth is None:
            await self._release(key)
            return Unavailable("wa_token_missing")
        try:
            r = await self.transport("POST", self._url("media"), {
                "headers": auth, "data": {"messaging_product": "whatsapp"},
                "files": {"file": ("proof.ogg", data, "audio/ogg; codecs=opus")}})
        except httpx.HTTPError as e:
            await self._release(key)
            return Unavailable(type(e).__name__)
        if r.status_code >= 300:
            return await self._failed(key, r)
        media_id = r.json().get("id")
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": e164(to), "type": "audio",
                "audio": {"id": media_id, "voice": True}}
        return await self._post_message(key, body)

    async def download_media(self, media_id: str) -> tuple[bytes, str] | None:
        """Inbound media: GET /<version>/<MEDIA_ID> -> {url, mime_type}, then GET url with the same bearer
        token (Meta media reference; the url expires after 5 minutes, so this runs right away). <= 5 MB."""
        auth = await self._auth()
        if auth is None or not media_id:
            return None
        try:
            r = await self.transport("GET", f"{GRAPH}/{self.cfg.wa_graph_version}/{media_id}", {"headers": auth})
            if r.status_code >= 300:
                return None
            j = r.json()
            if not j.get("url"):
                return None
            r2 = await self.transport("GET", j["url"], {"headers": auth})
        except httpx.HTTPError:
            return None
        if r2.status_code >= 300 or not r2.content or len(r2.content) > 5 * 1024 * 1024:
            return None
        return r2.content, (j.get("mime_type") or "image/jpeg").split(";")[0]

    # ---------------------------------------------------------------- internals
    def allowed(self, to: str) -> bool:
        """Hard recipient allowlist (WA_RECIPIENT_ALLOWLIST). An empty list allows nobody."""
        return e164(to) in self.cfg.wa_recipient_allowlist

    async def _claim(self, key: str, meta: dict) -> Ok | Duplicate | Refused:
        if not self.allowed(meta.get("to", "")):
            log.warning("send refused: recipient not on the allowlist")   # the number itself is not logged
            return Refused("not_allowlisted")
        if not self.cfg.wa_send_enabled:
            return Refused("disabled")                                  # master switch: nothing leaves
        ref = self.db.collection("messages").document(key)
        try:
            await ref.create({"state": "SENDING", "created_at": self.now(), **meta})
            return Ok(None)
        except gexc.AlreadyExists:
            snap = await ref.get()
            d = snap.to_dict() or {}
            if d.get("state") in ("SENT", "SENDING", "UNKNOWN") or d.get("wamid"):   # UNKNOWN: never auto-resend
                return Duplicate(d.get("wamid"))
            if d.get("state") == "FAILED" and d.get("terminal"):
                return Refused(d.get("reason", "failed"))
            await ref.update({"state": "SENDING", "retry_at": self.now()})      # retryable failure: try again
            return Ok(None)

    async def _release(self, key: str) -> None:
        """Known failure before Meta saw anything: let a later sweep retry."""
        await self.db.collection("messages").document(key).update({"state": "RETRY"})

    async def _send(self, key: str, body: dict, meta: dict):
        claimed = await self._claim(key, {**meta, "to": body["to"]})   # "to" set last: meta cannot override it
        if not isinstance(claimed, Ok):
            return claimed
        if await self._auth() is None:
            await self._release(key)
            return Unavailable("wa_token_missing")
        return await self._post_message(key, body)

    async def _post_message(self, key: str, body: dict):
        try:
            r = await self.transport("POST", self._url("messages"), {"headers": await self._auth(), "json": body})
        except httpx.HTTPError as e:
            # Unknown outcome: Meta may have accepted it. Keep SENDING so no automatic resend doubles it.
            await self.db.collection("messages").document(key).update({"state": "UNKNOWN", "reason": type(e).__name__})
            return Unavailable(type(e).__name__)
        if r.status_code >= 300:
            return await self._failed(key, r)
        wamid = ((r.json().get("messages") or [{}])[0]).get("id")
        await self.db.collection("messages").document(key).update(
            {"state": "SENT", "wamid": wamid, "sent_at": self.now()})
        if wamid:
            await self.db.collection("wamids").document(wamid).set({"key": key})
        return Ok(Sent(wamid))

    async def _failed(self, key: str, r: httpx.Response):
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        code = err.get("code")
        if code in NO_WINDOW_CODES:
            result, terminal = Refused("no_window"), True
        elif r.status_code == 429 or code in RATE_CODES:
            result, terminal = RateLimited(None), False
        elif r.status_code >= 500:
            result, terminal = Unavailable(f"meta_{r.status_code}"), False
        else:
            result, terminal = Refused(f"meta_{code or r.status_code}"), True
        detail = str((err.get("error_data") or {}).get("details") or err.get("message") or "")[:200]
        log.warning("whatsapp send failed key=%s status=%s code=%s", key, r.status_code, code)
        await self.db.collection("messages").document(key).update(
            {"state": "FAILED", "terminal": terminal, "reason": getattr(result, "reason", type(result).__name__),
             "code": code, "detail": detail, "failed_at": self.now()})
        return result

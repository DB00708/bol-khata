"""Notifier: work after the reply that must not be lost (HLD sections 4 and 7, Contracts 5 and 6).

- Outbox rows (written inside the commit transaction) are processed right after the reply
  (best effort, in the background) and by the 5-minute sweep (`/internal/cron/outbox-sweep`).
- SEND_RECEIPT -> receipt to the customer: free text inside the 24 h window, else the approved
  `udhaar_receipt_hi` template. Key `rcpt-<shop>-<seq>`: one receipt per entry, ever.
- SCHEDULE_REMINDER -> Cloud Task at the due date 10:00 IST, task id = first 32 hex of
  sha256("rem|shop|customer|due"); ALREADY_EXISTS = success.
- Reminder task -> `udhaar_reminder_hi` with a /pay/{token} link, only if the balance is > 0.
- Proof -> the customer's own clip as a voice note inside the window (Ogg/Opus only), with a
  /proof/{token} link; outside the window Refused(no_window) (tell the owner to send the reminder
  first). Key `proof-<shop>-<seq>-<date>`: one proof per entry per day.
- Inbound webhook: a customer message opens the window for 24 h; "NAHI" within 24 h of the
  latest receipt marks that entry DISPUTED (balances never change here; LLD section 2).
Customers without a phone or without reminder opt-in get nothing: no message reaches a stranger.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets as pysecrets
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable

from google.api_core import exceptions as gexc
from google.cloud.firestore_v1.base_query import FieldFilter

from app.config import Settings, settings as default_settings
from app.ledger import speech
from app.notifier.remux import opus_channels, webm_to_ogg
from app.notifier.whatsapp import WhatsApp, e164
from app.results import Duplicate, NotFound, Ok, Refused, Unavailable

log = logging.getLogger("bolkhata.notifier")
IST = timezone(timedelta(hours=5, minutes=30))


def task_id(shop: str, cus: str, due: str) -> str:
    return hashlib.sha256(f"rem|{shop}|{cus}|{due}".encode()).hexdigest()[:32]


def rupees(paise: int) -> str:
    return speech.inr(paise).lstrip("₹")


class CloudTasksEnqueuer:
    """Creates the reminder task with an OIDC token for the runtime service account."""

    def __init__(self, cfg: Settings):
        self.cfg = cfg

    async def enqueue(self, name: str, url: str, body: bytes, when: datetime) -> str:
        from google.cloud import tasks_v2
        from google.protobuf import timestamp_pb2

        def _create():
            client = tasks_v2.CloudTasksClient()
            parent = client.queue_path(self.cfg.project, self.cfg.tasks_location, self.cfg.tasks_queue)
            ts = timestamp_pb2.Timestamp()
            ts.FromDatetime(when.astimezone(timezone.utc))
            task = {"name": f"{parent}/tasks/{name}", "schedule_time": ts,
                    "http_request": {"http_method": tasks_v2.HttpMethod.POST, "url": url, "body": body,
                                     "headers": {"Content-Type": "application/json"},
                                     "oidc_token": {"service_account_email": self.cfg.tasks_service_account,
                                                    "audience": self.cfg.public_base_url}}}
            try:
                client.create_task(parent=parent, task=task)
                return "created"
            except gexc.AlreadyExists:
                return "exists"
        return await asyncio.to_thread(_create)


class Notifier:
    def __init__(self, db, wa: WhatsApp, cfg: Settings = default_settings, enqueuer=None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), clips=None):
        self.db = db
        self.wa = wa
        self.cfg = cfg
        self.enqueuer = enqueuer or CloudTasksEnqueuer(cfg)
        self.now = now
        self.clips = clips

    # ---------------------------------------------------------------- refs
    def shop(self, shop_id):
        return self.db.collection("shops").document(shop_id)

    def customer(self, shop_id, cus):
        return self.shop(shop_id).collection("customers").document(cus)

    async def _entry(self, shop_id: str, seq: int) -> dict | None:
        s = await self.shop(shop_id).collection("entries").document(f"{seq:08d}").get()
        return s.to_dict() if s.exists else None

    def _window_open(self, c: dict) -> bool:
        until = c.get("window_open_until")
        if isinstance(until, datetime) and until > self.now():
            return True
        # Demo-only flag: allowlisted numbers only, so a real customer is never assumed to be in a window.
        return bool(self.cfg.wa_assume_window and c.get("phone_e164")
                    and e164(c["phone_e164"]) in self.cfg.wa_recipient_allowlist)

    # ---------------------------------------------------------------- tokens (pay, proof)
    async def make_token(self, kind: str, data: dict[str, Any], days: int) -> str:
        tok = pysecrets.token_urlsafe(16)                          # 128-bit
        await self.db.collection(f"{kind}_tokens").document(tok).set(
            {**data, "expires_at": self.now() + timedelta(days=days), "created_at": self.now()})
        return tok

    async def read_token(self, kind: str, tok: str) -> dict | None:
        if not tok or len(tok) > 64:
            return None
        s = await self.db.collection(f"{kind}_tokens").document(tok).get()
        if not s.exists:
            return None
        d = s.to_dict()
        return d if d.get("expires_at") and d["expires_at"] > self.now() else None

    def link(self, path: str) -> str:
        return f"{self.cfg.public_base_url.rstrip('/')}{path}"

    # ---------------------------------------------------------------- outbox
    async def sweep(self, limit: int = 50, shop_id: str | None = None) -> dict[str, int]:
        # Single-field filters only (automatic indexes; no composite index to deploy).
        col = self.db.collection("outbox")
        q = (col.where(filter=FieldFilter("payload.shop_id", "==", shop_id)).limit(500) if shop_id
             else col.where(filter=FieldFilter("state", "in", ["PENDING", "RETRY"])).limit(limit))
        counts: dict[str, int] = {}
        async for snap in q.stream():
            row = snap.to_dict()
            if row.get("state") not in ("PENDING", "RETRY"):
                continue
            outcome = await self.process(snap.id, row)
            counts[outcome] = counts.get(outcome, 0) + 1
        return counts

    async def process(self, row_id: str, row: dict) -> str:
        ref = self.db.collection("outbox").document(row_id)
        kind, p = row.get("kind"), row.get("payload") or {}
        try:
            if kind == "SEND_RECEIPT":
                r = await self.send_receipt(p["shop_id"], int(p["seq"]))
            elif kind == "SCHEDULE_REMINDER":
                r = await self.schedule_reminder(p["shop_id"], p["customer_id"], p["due_date"])
            else:
                r = Refused(f"unknown_kind_{kind}")
        except Exception as e:                                      # noqa: BLE001  the sweep must go on
            log.exception("outbox row %s failed", row_id)
            r = Unavailable(type(e).__name__)
        attempts = int(row.get("attempts", 0)) + 1
        if isinstance(r, (Ok, Duplicate)):
            state, reason = "DONE", None
        elif isinstance(r, Refused):
            state, reason = ("SKIPPED" if r.reason in ("no_phone", "no_opt_in", "disabled") else "FAILED"), r.reason
        else:
            state, reason = ("RETRY" if attempts < 6 else "FAILED"), type(r).__name__ + ":" + str(getattr(r, "dependency", ""))
        await ref.update({"state": state, "attempts": attempts, "reason": reason, "updated_at": self.now()})
        return state

    # ---------------------------------------------------------------- receipt
    async def send_receipt(self, shop_id: str, seq: int):
        if not self.cfg.receipts_enabled:
            return Refused("disabled")
        e = await self._entry(shop_id, seq)
        if e is None:
            return NotFound("entry")
        cs = await self.customer(shop_id, e["customer_id"]).get()
        c = cs.to_dict() or {}
        if not c.get("phone_e164"):
            return Refused("no_phone")
        if not c.get("reminder_opt_in"):
            return Refused("no_opt_in")
        what = f"{e.get('item') or ''} udhaar".strip() if e["type"] == "CREDIT" else "jama"
        bal = int(c.get("balance_paise", 0))
        bal_txt = rupees(bal) if bal >= 0 else f"0 (advance ₹{rupees(-bal)})"
        shop = (await self.shop(shop_id).get()).to_dict() or {}
        # Order = the approved udhaar_receipt_hi body: {{1}} name, {{2}} shop, {{3}} amount, {{4}} what,
        # {{5}} balance, {{6}} hash (tests/emulator/test_notifier.py checks it against the approved text).
        params = [c.get("name", ""), shop.get("name") or self.cfg.upi_payee_name, rupees(e["amount_paise"]), what,
                  bal_txt, e["entry_hash"][:12]]
        key = f"rcpt-{shop_id}-{seq}"
        meta = {"shop_id": shop_id, "customer_id": e["customer_id"], "seq": seq, "purpose": "receipt"}
        if self._window_open(c):
            text = (f"Namaste {params[0]} ji, {params[1]} mein ₹{params[2]} {params[3]} likha gaya. "
                    f"Kul baaki ₹{params[4]}. Hash {params[5]}. Galat ho to NAHI likhein.")
            return await self.wa.send_text(c["phone_e164"], text, key, meta)
        return await self.wa.send_template(c["phone_e164"], self.cfg.wa_template_receipt, params, key, meta)

    # ---------------------------------------------------------------- reminder
    async def schedule_reminder(self, shop_id: str, cus: str, due: str):
        if not self.cfg.reminders_enabled:
            return Refused("disabled")
        if not self.cfg.public_base_url:
            return Unavailable("public_base_url")
        d = datetime.fromisoformat(due).date()
        when = datetime.combine(d, dtime(10, 0), tzinfo=IST)
        import json
        body = json.dumps({"shop_id": shop_id, "customer_id": cus, "due_date": due}).encode()
        r = await self.enqueuer.enqueue(task_id(shop_id, cus, due), self.link("/internal/tasks/reminder"), body, when)
        return Ok(r)

    async def send_reminder(self, shop_id: str, cus: str, due: str = "", manual: bool = False):
        """Cloud Task handler, also the `send_reminder` tool (manual=True: key per day, not per due date)."""
        cs = await self.customer(shop_id, cus).get()
        if not cs.exists:
            return NotFound("customer")
        c = cs.to_dict()
        if not c.get("phone_e164"):
            return Refused("no_phone")
        if not c.get("reminder_opt_in"):
            return Refused("no_opt_in")
        bal = int(c.get("balance_paise", 0))
        if bal <= 0:
            return Refused("nothing_due")
        shop = (await self.shop(shop_id).get()).to_dict() or {}
        tok = await self.make_token("pay", {"shop_id": shop_id, "customer_id": cus, "amount_paise": bal},
                                    self.cfg.pay_token_days)
        params = [c.get("name", ""), shop.get("name", self.cfg.upi_payee_name), rupees(bal), self.link(f"/pay/{tok}")]
        day = self.now().astimezone(IST).date().isoformat()
        key = f"rem-{shop_id}-{cus}-{day if manual else due}"
        meta = {"shop_id": shop_id, "customer_id": cus, "purpose": "reminder"}
        if self._window_open(c):        # inside the 24 h window: free text, no template needed
            text = (f"Namaste {params[0]} ji, {params[1]} mein aapka ₹{params[2]} baaki hai. "
                    f"UPI se dene ke liye: {params[3]}")
            return await self.wa.send_text(c["phone_e164"], text, key, meta)
        return await self.wa.send_template(c["phone_e164"], self.cfg.wa_template_reminder, params, key, meta)

    # ---------------------------------------------------------------- proof
    async def send_proof(self, shop_id: str, cus: str, seq: int = 0):
        cs = await self.customer(shop_id, cus).get()
        if not cs.exists:
            return NotFound("customer")
        c = cs.to_dict()
        if not c.get("phone_e164"):
            return Refused("no_phone")
        if not c.get("reminder_opt_in"):
            return Refused("no_opt_in")
        e = None
        if seq:
            e = await self._entry(shop_id, seq)
        else:                                                       # latest confirmed credit of this customer
            async for s in self.shop(shop_id).collection("entries").order_by("seq", direction="DESCENDING").limit(200).stream():
                d = s.to_dict()
                if d.get("customer_id") == cus and d.get("type") == "CREDIT":
                    e = d
                    break
        if e is None or e.get("customer_id") != cus:
            return NotFound("entry")
        if e.get("proof_status") != "CONFIRMED" or not e.get("customer_clip_sha256"):
            return Refused("no_proof")
        if not self._window_open(c):
            return Refused("no_window")
        tok = await self.make_token("proof", {"shop_id": shop_id, "seq": e["seq"]}, self.cfg.proof_token_days)
        when = e["committed_at"].astimezone(IST)
        caption = (f"{when.day} {when:%b}, {speech.inr(e['amount_paise'])} {e.get('item', '')}, aapki awaaz mein "
                   f"confirm. Hash {e['entry_hash'][:12]}… Sunein: {self.link(f'/proof/{tok}')}")
        day = self.now().astimezone(IST).date().isoformat()
        base = f"proof-{shop_id}-{e['seq']}-{day}"
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": e["seq"], "purpose": "proof"}
        text_r = await self.wa.send_text(c["phone_e164"], caption, f"{base}-text", meta)
        if not isinstance(text_r, (Ok, Duplicate)):
            return text_r
        # The voice note itself: Ogg/Opus mono only. A Chrome WebM clip is remuxed (D22, no
        # re-encode); if that fails the link above still carries the proof.
        audio = await self.clips.get(shop_id, e["customer_clip_sha256"]) if self.clips else None
        voice = None
        if audio and audio[:4] == b"OggS" and opus_channels(audio) == 1:
            voice = audio
        elif audio:
            voice = await webm_to_ogg(audio)
        if voice:
            await self.wa.send_audio(c["phone_e164"], voice, "audio/ogg", f"{base}-audio", meta)
        return text_r

    # ---------------------------------------------------------------- webhook
    async def handle_webhook(self, payload: dict) -> dict[str, int]:
        counts = {"statuses": 0, "messages": 0, "disputes": 0}
        for entry in payload.get("entry") or []:
            for ch in entry.get("changes") or []:
                if ch.get("field") != "messages":
                    continue
                v = ch.get("value") or {}
                for st in v.get("statuses") or []:
                    try:
                        await self._status(st)
                    except Exception:                       # noqa: BLE001  a status must never block messages
                        log.exception("status update skipped")
                    counts["statuses"] += 1
                for m in v.get("messages") or []:
                    disputed = await self._inbound(m)
                    counts["messages"] += 1
                    counts["disputes"] += int(bool(disputed))
        return counts

    async def _status(self, st: dict) -> None:
        wamid = st.get("id")
        if not wamid:
            return
        link = await self.db.collection("wamids").document(wamid).get()
        if not link.exists:
            return
        upd = {f"status_{st.get('status')}_at": self.now(), "last_status": st.get("status")}
        if st.get("errors"):
            upd["errors"] = [{"code": x.get("code"), "title": x.get("title")} for x in st["errors"]][:3]
        try:
            await self.db.collection("messages").document(link.to_dict()["key"]).update(upd)
        except gexc.NotFound:
            return                                          # record removed (demo reset): nothing to update

    async def _inbound(self, m: dict):
        """Dedupe by wamid (Meta retries for up to 7 days), open the window, handle NAHI."""
        mid = m.get("id")
        if not mid or not m.get("from"):
            return None
        seen = self.db.collection("inbound").document(mid)
        try:
            await seen.create({"at": self.now(), "type": m.get("type")})
        except gexc.AlreadyExists:
            return None
        try:
            return await self._inbound_once(m)
        except Exception:
            await seen.delete()                             # not handled: let Meta's retry run it again
            raise

    async def _inbound_once(self, m: dict):
        ph = await self.db.collection("phones").document(e164(m["from"])).get()
        if not ph.exists:
            return None                                             # not one of our customers
        shop_id, cus = ph.to_dict()["shop_id"], ph.to_dict()["customer_id"]
        now = self.now()
        await self.customer(shop_id, cus).set({"window_open_until": now + timedelta(hours=self.cfg.window_hours)}, merge=True)
        text = ((m.get("text") or {}).get("body") or "").strip().upper().strip(".!")
        if text not in ("NAHI", "NAHIN", "NO"):
            return None
        return await self.handle_customer_reply(shop_id, cus, now)

    async def handle_customer_reply(self, shop_id: str, cus: str, received_at: datetime):
        """NAHI within 24 h of the latest receipt -> that entry DISPUTED (conditional, once)."""
        latest = None
        async for s in self.db.collection("messages").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            d = s.to_dict()
            if d.get("shop_id") == shop_id and d.get("purpose") == "receipt" and d.get("sent_at"):
                if latest is None or d["sent_at"] > latest["sent_at"]:
                    latest = d
        if latest is None or received_at - latest["sent_at"] > timedelta(hours=24):
            return None
        ref = self.shop(shop_id).collection("entries").document(f"{int(latest['seq']):08d}")
        from google.cloud import firestore

        @firestore.async_transactional
        async def run(tx):
            s = await ref.get(transaction=tx)
            if not s.exists or s.to_dict().get("dispute_status") not in (None, "NONE"):
                return None
            tx.update(ref, {"dispute_status": "DISPUTED", "disputed_at": received_at})
            return int(latest["seq"])
        return await run(self.db.transaction())

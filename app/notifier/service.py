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
        if self._window_open(c):        # inside the 24 h window: interactive message, no template needed
            if e["type"] == "CREDIT":
                text = (f"Namaste {params[0]} ji, {params[1]} mein ₹{params[2]} {params[3]} likha gaya. "
                        f"Kul baaki ₹{params[4]}. Hash {params[5]}.")
                return await self.wa.send_buttons(c["phone_e164"], text,
                                                  [(f"ack:{seq}", "Sahi hai"), (f"dis:{seq}", "Galat hai")], key, meta)
            text = f"₹{params[2]} mil gaye. Kul baaki ₹{params[4]}. Dhanyavaad!"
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
        if self._window_open(c):        # inside the 24 h window: CTA URL button, no template needed
            text = f"Namaste {params[0]} ji, {params[1]} mein aapka ₹{params[2]} baaki hai."
            return await self.wa.send_cta(c["phone_e164"], text, f"₹{params[2]} Pay karein", params[3], key, meta)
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
        action, seq = classify_reply(m)
        if action == "dis":
            return await (self.dispute(shop_id, cus, seq, now) if seq else self.handle_customer_reply(shop_id, cus, now))
        if action == "ack":
            await self.acknowledge(shop_id, cus, seq, now)
        elif action == "paid":
            await self.claim_payment(shop_id, cus, now)
        return None

    async def _latest_receipt_seq(self, shop_id: str, cus: str, received_at: datetime) -> int | None:
        """A typed reply (no button id) refers to the latest receipt of the last 24 h."""
        latest = None
        async for s in self.db.collection("messages").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            d = s.to_dict()
            if d.get("shop_id") == shop_id and d.get("purpose") == "receipt" and d.get("sent_at"):
                if latest is None or d["sent_at"] > latest["sent_at"]:
                    latest = d
        if latest is None or received_at - latest["sent_at"] > timedelta(hours=24):
            return None
        return int(latest["seq"])

    async def handle_customer_reply(self, shop_id: str, cus: str, received_at: datetime):
        """Typed NAHI within 24 h of the latest receipt -> that entry DISPUTED (conditional, once)."""
        return await self.dispute(shop_id, cus, None, received_at)

    async def _mark(self, shop_id: str, cus: str, seq: int, field: str, value: str, at: datetime) -> bool:
        """Set a customer-reply status on the entry once. The entry must belong to this customer
        (a button id is customer input). Balances never change here (LLD section 2)."""
        ref = self.shop(shop_id).collection("entries").document(f"{int(seq):08d}")
        from google.cloud import firestore

        @firestore.async_transactional
        async def run(tx):
            s = await ref.get(transaction=tx)
            d = s.to_dict() if s.exists else None
            if not d or d.get("customer_id") != cus or d.get("type") != "CREDIT":
                return False
            if d.get(field) not in (None, "NONE"):
                return False
            if field == "ack_status" and d.get("dispute_status") not in (None, "NONE"):
                return False                                        # disputed first: a later "Sahi hai" is ignored
            tx.update(ref, {field: value, f"{value.lower()}_at": at})
            return True
        return await run(self.db.transaction())

    async def dispute(self, shop_id: str, cus: str, seq: int | None, at: datetime):
        """"Galat hai" / NAHI: mark DISPUTED once, then send the customer their own confirmation."""
        seq = seq or await self._latest_receipt_seq(shop_id, cus, at)
        if not seq or not await self._mark(shop_id, cus, seq, "dispute_status", "DISPUTED", at):
            return None
        try:
            await self.send_dispute_proof(shop_id, cus, seq)
        except Exception:                                           # noqa: BLE001  the dispute is saved either way
            log.exception("dispute proof send failed")
        return seq

    async def send_dispute_proof(self, shop_id: str, cus: str, seq: int):
        """The clip goes only to the customer who spoke it: entry.customer_id == the sender, and the
        phone comes from that customer's own record."""
        e = await self._entry(shop_id, seq)
        c = (await self.customer(shop_id, cus).get()).to_dict() or {}
        if not e or e.get("customer_id") != cus or not c.get("phone_e164"):
            return NotFound("entry")
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "dispute_proof"}
        base = f"disp-{shop_id}-{seq}"
        if e.get("proof_status") != "CONFIRMED" or not e.get("customer_clip_sha256"):
            return await self.wa.send_text(c["phone_e164"], "Is entry ka voice proof nahi hai; dukaan pe baat karein.",
                                           f"{base}-text", meta)
        audio = await self.clips.get(shop_id, e["customer_clip_sha256"]) if self.clips else None
        voice = None
        if audio and audio[:4] == b"OggS" and opus_channels(audio) == 1:
            voice = audio
        elif audio:
            voice = await webm_to_ogg(audio)
        when = e["committed_at"].astimezone(IST)
        text = (f"Ye aapki {when.day} {when:%b} ki awaaz hai jisme aapne {speech.inr(e['amount_paise'])} "
                f"{e.get('item', '')} confirm kiya tha. Hash {e['entry_hash'][:12]}. "
                f"Fir bhi galat lage to dukaan pe baat karein.").replace("  ", " ")
        if voice:
            await self.wa.send_audio(c["phone_e164"], voice, "audio/ogg", f"{base}-audio", meta)
        else:                                                       # remux failed: the link carries the proof
            tok = await self.make_token("proof", {"shop_id": shop_id, "seq": seq}, self.cfg.proof_token_days)
            text += f" Sunein: {self.link(f'/proof/{tok}')}"
        return await self.wa.send_text(c["phone_e164"], text, f"{base}-text", meta)

    async def acknowledge(self, shop_id: str, cus: str, seq: int | None, at: datetime):
        """"Sahi hai": mark the receipt acknowledged once, then one follow-up with the pay button."""
        seq = seq or await self._latest_receipt_seq(shop_id, cus, at)
        if not seq or not await self._mark(shop_id, cus, seq, "ack_status", "ACKED", at):
            return None
        c = (await self.customer(shop_id, cus).get()).to_dict() or {}
        bal = int(c.get("balance_paise", 0))
        if not c.get("phone_e164") or bal <= 0:
            return None
        tok = await self.make_token("pay", {"shop_id": shop_id, "customer_id": cus, "amount_paise": bal},
                                    self.cfg.pay_token_days)
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "ack_followup"}
        text = f"Dhanyavaad {c.get('name', '')} ji. Kul baaki ₹{rupees(bal)}. Jab chahein, yahan se de sakte hain:"
        r = await self.wa.send_cta(c["phone_e164"], text, f"₹{rupees(bal)} Pay karein", self.link(f"/pay/{tok}"),
                                   f"ack-{shop_id}-{seq}-pay", meta)
        # A CTA URL message holds one URL button and no reply buttons (Meta schema), so the
        # "Maine pay kar diya" button goes in a second message.
        await self.wa.send_buttons(c["phone_e164"], "UPI se de diya ho to yahan batayein.",
                                   [(f"paid:{seq}", "Maine pay kar diya")], f"ack-{shop_id}-{seq}-paid", meta)
        return r

    def claim_ref(self, shop_id: str, cus: str):
        return self.shop(shop_id).collection("claims").document(cus)

    async def claim_payment(self, shop_id: str, cus: str, at: datetime):
        """"Maine pay kar diya": a pending claim for the full balance, one open claim per customer.
        It never changes the balance; only the owner's Haan commits a payment."""
        cref, cusref = self.claim_ref(shop_id, cus), self.customer(shop_id, cus)
        from google.cloud import firestore

        @firestore.async_transactional
        async def run(tx):
            cl = await cref.get(transaction=tx)
            cs = await cusref.get(transaction=tx)
            if cl.exists and cl.to_dict().get("state") in ("PENDING", "CONFIRMING"):
                return False
            c = cs.to_dict() if cs.exists else {}
            bal = int(c.get("balance_paise", 0))
            if bal <= 0:
                return False
            tx.set(cref, {"customer_id": cus, "customer_name": c.get("name", ""), "amount_paise": bal,
                          "state": "PENDING", "source": "customer_claim", "claim_id": f"{int(at.timestamp())}",
                          "created_at": at})
            return True
        return await run(self.db.transaction())

    async def reject_claim_notice(self, shop_id: str, cus: str, claim_id: str):
        c = (await self.customer(shop_id, cus).get()).to_dict() or {}
        if not c.get("phone_e164") or not self._window_open(c):
            return Refused("no_window")
        return await self.wa.send_text(c["phone_e164"], "Payment abhi nahi dikha, dukaan pe baat karein.",
                                       f"claimno-{shop_id}-{cus}-{claim_id}",
                                       {"shop_id": shop_id, "customer_id": cus, "purpose": "claim_rejected"})


DISPUTE_WORDS = {"NAHI", "NAHIN", "NO", "GALAT", "GALAT HAI", "GALAT H", "GALAT HE"}
ACK_WORDS = {"HAAN", "HAN", "HA", "HAA", "HAAN JI", "HA JI", "YES", "OK", "SAHI", "SAHI HAI", "SAHI H", "SAHI HE",
             "HA SAHI", "HA SAHI H", "HA SAHI HAI", "HAAN SAHI", "HAAN SAHI HAI", "HAAN SAHI H", "THEEK HAI", "THIK HAI"}
PAID_WORDS = {"MAINE PAY KAR DIYA", "PAY KAR DIYA", "DE DIYA", "MAINE DE DIYA"}


def classify_reply(m: dict) -> tuple[str | None, int | None]:
    """-> (action, seq). Button ids (ours: "ack:12", "dis:12", "paid:12") win over text. Shapes:
    interactive.button_reply {id, title} for reply buttons; button {payload, text} for template
    quick replies; text.body for typed replies (Meta webhook reference)."""
    t = m.get("type")
    rid, words = "", ""
    if t == "interactive":
        br = (m.get("interactive") or {}).get("button_reply") or {}
        rid, words = br.get("id") or "", br.get("title") or ""
    elif t == "button":
        b = m.get("button") or {}
        rid, words = b.get("payload") or "", b.get("text") or ""
    elif t == "text":
        words = (m.get("text") or {}).get("body") or ""
    kind, _, num = rid.partition(":")
    if kind in ("ack", "dis", "paid"):
        return kind, (int(num) if num.isdigit() else None)
    w = " ".join(words.upper().replace(".", " ").replace("!", " ").replace(",", " ").split())
    if w in DISPUTE_WORDS:
        return "dis", None
    if w in ACK_WORDS:
        return "ack", None
    if w in PAID_WORDS:
        return "paid", None
    return None, None

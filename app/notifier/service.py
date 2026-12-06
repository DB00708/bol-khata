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
import contextvars
import hashlib
import logging
import re
from dataclasses import dataclass
import secrets as pysecrets
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable

from google.api_core import exceptions as gexc
from google.cloud.firestore_v1.base_query import FieldFilter

from app.config import Settings, settings as default_settings
from app.ledger import speech
from app.notifier.remux import join_exchange, opus_channels, webm_to_ogg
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


_REPLIES: contextvars.ContextVar = contextvars.ContextVar("bk_replies", default=None)
FALLBACK_TEXT = "Shukriya, humein mil gaya. {owner} jald confirm karenge."   # .format(owner=...)
NOT_OURS, QUIET = object(), object()


class _Tracked:
    """Wraps the WhatsApp client: every send made while handling one inbound message is noted, so the
    handler knows whether the customer got a reply (Ok = sent now, Duplicate = sent before)."""

    def __init__(self, wa):
        self._wa = wa

    def __getattr__(self, name):
        attr = getattr(self._wa, name)
        if not (name.startswith("send_") and callable(attr)):
            return attr

        async def call(*a, **k):
            r = await attr(*a, **k)
            box = _REPLIES.get()
            if box is not None and isinstance(r, (Ok, Duplicate)):
                box.append(name)
            return r
        return call


class Notifier:
    def __init__(self, db, wa: WhatsApp, cfg: Settings = default_settings, enqueuer=None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), clips=None, reader=None):
        self.reader = reader                                        # payproof.ScreenshotReader
        self.db = db
        self.wa = _Tracked(wa)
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
                # Human wording (no hash, no entry number): time + item + amount. The entry stays mapped
                # through this message's id (context of the button tap).
                text = (f"Namaste {params[0]} ji, {self._when(e['committed_at'])} baje {params[1]} mein ₹{params[2]} "
                        f"{params[3]} likha gaya. Kul baaki ₹{params[4]}.")
                r = await self.wa.send_buttons(c["phone_e164"], text,
                                               [(f"ack:{seq}", "Sahi hai"), (f"dis:{seq}", "Galat hai")], key, meta)
            else:
                d = await self.due(shop_id, e["customer_id"])
                r = await self.wa.send_text(c["phone_e164"], f"₹{params[2]} mil gaye. Abhi ₹{rupees(max(d.payable, 0))} "
                                            "baaki hai. Dhanyavaad!", key, meta)
        else:
            r = await self.wa.send_template(c["phone_e164"], self.cfg.wa_template_receipt, params, key, meta)
        if isinstance(r, Ok) and e["type"] == "CREDIT":
            await self._receipt_created(shop_id, e, getattr(r.value, "wamid", None))
        return r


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
        d = await self.due(shop_id, cus)
        bal = d.payable                 # only what the customer agreed to (flow.md principle 3)
        if bal <= 0:
            return Refused("nothing_due")
        shop = (await self.shop(shop_id).get()).to_dict() or {}
        charge = self._charge(c, bal)
        tok = await self.make_token("pay", {"shop_id": shop_id, "customer_id": cus, "amount_paise": charge},
                                    self.cfg.pay_token_days)
        params = [c.get("name", ""), shop.get("name", self.cfg.upi_payee_name), rupees(bal), self.link(f"/pay/{tok}")]
        day = self.now().astimezone(IST).date().isoformat()
        key = f"rem-{shop_id}-{cus}-{day if manual else due}"
        meta = {"shop_id": shop_id, "customer_id": cus, "purpose": "reminder"}
        if self._window_open(c):        # inside the 24 h window: CTA URL button, no template needed
            text = f"Namaste {params[0]} ji, {params[1]} mein aapka ₹{params[2]} baaki hai.{self._pending_note(d)}"
            return await self.wa.send_cta(c["phone_e164"], text, f"₹{rupees(charge)} Pay karein", params[3], key, meta)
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
        """Dedupe by wamid (Meta retries for up to 7 days). The raw message is stored so the sweep can
        process it again after a failure. Every message from a customer gets some reply."""
        mid = m.get("id")
        if not mid or not m.get("from"):
            return None
        seen = self.db.collection("inbound").document(mid)
        try:
            await seen.create({"at": self.now(), "type": m.get("type"), "msg": m, "state": "PROCESSING", "attempts": 1})
        except gexc.AlreadyExists:
            return None
        return await self._process_inbound(seen, m, 1)

    async def _process_inbound(self, ref, m: dict, attempt: int):
        box: list = []
        tok = _REPLIES.set(box)
        try:
            out = await self._inbound_once(m)
        except Exception as e:                                      # noqa: BLE001  never leave a customer unanswered
            log.exception("inbound %s failed (attempt %d)", m.get("id"), attempt)
            dead = attempt >= self.cfg.inbound_max_attempts
            await ref.update({"state": "DEAD" if dead else "FAILED", "attempts": attempt,
                              "error": type(e).__name__, "failed_at": self.now()})
            await self._fallback(m, error=True)
            return None
        finally:
            _REPLIES.reset(tok)
        await ref.update({"state": "DONE", "attempts": attempt, "done_at": self.now()})
        if attempt > 1:
            await self._resolve_alert(m)
        if out is NOT_OURS:
            return None
        if out is not QUIET and not box:
            await self._fallback(m)
        return out if isinstance(out, int) else None

    async def _fallback(self, m: dict, error: bool = False) -> None:
        """The polite catch-all reply + an owner card, for a message nothing else answered (stale button,
        unknown text, a message after a demo reset) or one that failed. Keyed by message id: once."""
        try:
            ph = await self.db.collection("phones").document(e164(m["from"])).get()
            if not ph.exists:
                return
            shop_id, cus = ph.to_dict()["shop_id"], ph.to_dict()["customer_id"]
            c = await self._cus(shop_id, cus)
            await self.wa.send_text(c.get("phone_e164") or e164(m["from"]),
                                    FALLBACK_TEXT.format(owner=await self._owner(shop_id)), f"fb-{m['id']}",
                                    {"shop_id": shop_id, "customer_id": cus, "purpose": "fallback"})
            await self._alert(shop_id, cus, c, m, error)
        except Exception:                                           # noqa: BLE001
            log.exception("fallback reply failed for %s", m.get("id"))

    async def _alert(self, shop_id: str, cus: str, c: dict, m: dict, error: bool) -> None:
        t = self.now().astimezone(IST)
        kind = m.get("type")
        said = (m.get("text") or {}).get("body") or ((m.get("interactive") or {}).get("button_reply") or {}).get("title") \
            or ((m.get("interactive") or {}).get("list_reply") or {}).get("title") or kind
        text = (f"Customer ka message process nahi hua: {c.get('name', '')} ji, {kind}, {t:%H:%M}. Unse ek baar baat karein."
                if error else f"{c.get('name', '')} ji ka message ({t:%H:%M}): \"{str(said)[:80]}\". Koi entry nahi badli.")
        await self.shop(shop_id).collection("alerts").document(m["id"]).set(
            {"customer_id": cus, "name": c.get("name", ""), "text": text, "state": "OPEN", "error": error,
             "message_type": kind, "created_at": self.now()}, merge=True)

    async def _resolve_alert(self, m: dict) -> None:
        ph = await self.db.collection("phones").document(e164(m["from"])).get()
        if ph.exists:
            ref = self.shop(ph.to_dict()["shop_id"]).collection("alerts").document(m["id"])
            if (await ref.get()).exists:
                await ref.update({"state": "RESOLVED", "resolved_at": self.now()})

    async def alerts(self, shop_id: str) -> list[dict]:
        out = []
        async for s in self.shop(shop_id).collection("alerts").where(filter=FieldFilter("state", "==", "OPEN")).stream():
            d = s.to_dict()
            out.append({"id": s.id, "text": d["text"], "error": d.get("error", False),
                        "created_at": d["created_at"].isoformat()})
        return sorted(out, key=lambda x: x["created_at"])

    async def dismiss_alert(self, shop_id: str, alert_id: str) -> dict:
        ref = self.shop(shop_id).collection("alerts").document(alert_id)
        if not (await ref.get()).exists:
            return {"status": 404, "error": "alert"}
        await ref.update({"state": "DISMISSED", "dismissed_at": self.now()})
        return {"status": 200, "outcome": "dismissed"}

    async def sweep_inbound(self, limit: int = 20) -> dict[str, int]:
        """Cloud Scheduler (every 5 min, with the outbox sweep): process again any inbound message left FAILED,
        or PROCESSING for over 5 minutes (instance died). Idempotent: every effect is keyed. At most 3
        tries; the third failure leaves it DEAD with the owner card already shown."""
        counts: dict[str, int] = {}
        q = self.db.collection("inbound").where(filter=FieldFilter("state", "in", ["FAILED", "PROCESSING"])).limit(limit)
        stale = self.now() - timedelta(seconds=self.cfg.inbound_stale_s)
        async for snap in q.stream():
            d = snap.to_dict()
            if not d.get("msg") or int(d.get("attempts", 1)) >= self.cfg.inbound_max_attempts:
                continue
            if d["state"] == "PROCESSING" and d.get("at") and d["at"] > stale:
                continue
            n = int(d.get("attempts", 1)) + 1
            await snap.reference.update({"state": "PROCESSING", "attempts": n})
            await self._process_inbound(snap.reference, d["msg"], n)
            st = (await snap.reference.get()).to_dict().get("state")
            counts[st] = counts.get(st, 0) + 1
        return counts

    async def _inbound_once(self, m: dict):
        ph = await self.db.collection("phones").document(e164(m["from"])).get()
        if not ph.exists:
            return NOT_OURS                                         # not one of our customers
        shop_id, cus = ph.to_dict()["shop_id"], ph.to_dict()["customer_id"]   # resolved from the sender's phone
        now = self.now()
        await self.customer(shop_id, cus).set({"window_open_until": now + timedelta(hours=self.cfg.window_hours)}, merge=True)
        if m.get("type") in ("image", "document"):
            await self.handle_screenshot(shop_id, cus, m, now)
            return None
        action, seq, ctx = classify_reply(m)
        if action is None:
            return None                                             # -> polite catch-all reply + owner card
        if action == "paid":
            await self.ask_screenshot(shop_id, cus, m)
            return None
        if ctx:                                     # the message the button sat on names the entry exactly
            seq = await self._seq_of_wamid(ctx)
            if not seq:
                return None                         # unknown or stale message (e.g. from before a demo reset)
        if action in ("dis", "ack") and not seq:
            if action == "dis":
                return await self.handle_customer_reply(shop_id, cus, now)
            return await self._typed(shop_id, cus, "ack", now)
        if action == "dis":
            r = await self.dispute(shop_id, cus, seq, now)
        elif action == "ack":
            r = await self.acknowledge(shop_id, cus, seq, now)
        elif action == "res":
            r = await self.resolve_by_customer(shop_id, cus, seq, now)
        else:
            r = await self.escalate(shop_id, cus, seq, now)
        if r is None:
            return await self._already_answered(shop_id, cus, seq, action, now)
        return r if isinstance(r, int) else None

    async def _already_answered(self, shop_id: str, cus: str, seq: int, action: str, now: datetime):
        """A tap that changes nothing. WhatsApp cannot disable buttons on a sent message, so the customer is
        told what was already chosen. A double tap of the same button (its state set < 2 min ago) stays quiet."""
        rc = await self._receipt(shop_id, seq)
        if not rc or rc.get("customer_id") != cus:
            return None                                             # -> catch-all reply
        st = rc.get("state")
        hist = rc.get("state_history") or []
        at = hist[-1].get("at") if hist else None
        if TARGET.get(action) == st and isinstance(at, datetime) and now - at < timedelta(seconds=self.cfg.double_tap_quiet_s):
            return QUIET
        what = cap(self._what(rc))
        owner = await self._owner(shop_id)
        text = {"ACKNOWLEDGED": f"{what} aap pehle hi sahi maan chuke hain.",
                "DISPUTED": f"{what} par aapne \"Galat hai\" chuna hai. Upar ki voice note sunkar \"Haan, sahi hai\" "
                            f"ya \"{self._talk_button(owner)}\" chunein.",
                "ESCALATED": f"{what} {owner} tak pahuncha di gayi hai. Wo jald aapse baat karenge.",
                "RESOLVED_BY_CUSTOMER": f"{what} sahi maani ja chuki hai.",
                "RESOLVED_BY_OWNER": f"{what} {owner} se baat ke baad sahi maani ja chuki hai.",
                "REVERSED": f"{what} hata di gayi thi.",
                "PENDING": f"{what} par abhi \"Sahi hai\" ya \"Galat hai\" chunein."}.get(st)
        if not text:
            return None
        await self.wa.send_text((await self._cus(shop_id, cus)).get("phone_e164", ""), text,
                                f"stale-{shop_id}-{seq}-{st}-{action}",
                                {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "already_answered"})
        return QUIET

    async def _seq_of_wamid(self, wamid: str) -> int | None:
        link = await self.db.collection("wamids").document(wamid).get()
        if not link.exists:
            return None
        msg = await self.db.collection("messages").document(link.to_dict()["key"]).get()
        d = msg.to_dict() if msg.exists else {}
        if d.get("wamid") != wamid:                 # the key was reused after a reset: not this message
            return None
        return int(d["seq"]) if d.get("seq") and d.get("purpose") in ("receipt", "dispute_proof") else None

    # ---------------------------------------------------------------- words and amounts
    def _when(self, ts: datetime) -> str:
        """"aaj 11:37" today, else "6 Dec 11:37" (IST). Customers see time + item, never hashes or entry numbers."""
        t, today = ts.astimezone(IST), self.now().astimezone(IST).date()
        return f"aaj {t:%H:%M}" if t.date() == today else f"{t.day} {t:%b} {t:%H:%M}"

    def _what(self, r: dict) -> str:
        return " ".join(f"{self._when(r['committed_at'])} wali ₹{rupees(r['amount_paise'])} {r.get('item') or ''} entry".split())

    async def due(self, shop_id: str, cus: str) -> "Due":
        """flow.md section 2. Payable = opening balance + ACKNOWLEDGED and RESOLVED credits - payments -
        reversals. The ledger balance already holds every entry (reversals and undos included), so
        payable = balance - credits whose receipt is PENDING (not billed yet) - DISPUTED/ESCALATED
        (held aside). A credit without a receipt record (no phone) counts as billed."""
        c = await self._cus(shop_id, cus)
        bal = int(c.get("balance_paise", 0))
        disputed, pending = 0, []
        q = self.shop(shop_id).collection("receipts").where(filter=FieldFilter("customer_id", "==", cus))
        async for s in q.stream():
            r = s.to_dict()
            if r.get("state") in HELD:
                disputed += int(r["amount_paise"])
            elif r.get("state") == "PENDING":
                pending.append(r)
        pending.sort(key=lambda r: r["seq"])
        return Due(bal - disputed - sum(int(r["amount_paise"]) for r in pending), disputed, pending, bal)

    def _pending_note(self, d: "Due", skip: int | None = None) -> str:
        return "".join(f" {cap(self._what(r))} ka jawab abhi baaki hai." for r in d.pending if r["seq"] != skip)

    def _charge(self, c: dict, due: int) -> int:
        """Amount on the Pay link. DEMO_PAY_AMOUNT_INR (allowlisted demo phone only) sets a tiny live test
        amount; it is 0 (off) by default and never applies to anyone else."""
        demo = int(self.cfg.demo_pay_amount_inr or 0)
        if demo > 0 and c.get("phone_e164") and e164(c["phone_e164"]) in self.cfg.wa_recipient_allowlist:
            return demo * 100
        return due

    async def _owner(self, shop_id: str) -> str:
        """The shopkeeper's name in customer messages ("Gupta ji"), never "dukaandaar": shop doc owner_name,
        else the OWNER_NAME setting."""
        s = await self.shop(shop_id).get()
        return ((s.to_dict() or {}).get("owner_name") if s.exists else None) or self.cfg.owner_name

    @staticmethod
    def _talk_button(owner: str) -> str:
        t = f"{owner} se baat"
        return t if len(t) <= 20 else "Baat karni hai"          # Meta: button title <= 20 characters

    async def _cus(self, shop_id: str, cus: str) -> dict:
        return (await self.customer(shop_id, cus).get()).to_dict() or {}

    async def _pay_prompt(self, shop_id: str, cus: str, text: str, keybase: str, meta: dict, skip: int | None = None):
        """Text with the payable amount + CTA "₹X Pay karein". "Maine pay kar diya" is NOT sent here: it
        comes 90 s after the Pay link is opened (flow.md B1, B2)."""
        c = await self._cus(shop_id, cus)
        ph = c.get("phone_e164")
        if not ph:
            return Refused("no_phone")
        d = await self.due(shop_id, cus)
        text = text.replace("{payable}", f"₹{rupees(max(d.payable, 0))}") + self._pending_note(d, skip)
        if d.payable <= 0:
            return await self.wa.send_text(ph, text, f"{keybase}-text", meta)
        charge = self._charge(c, d.payable)
        tok = await self.make_token("pay", {"shop_id": shop_id, "customer_id": cus, "amount_paise": charge},
                                    self.cfg.pay_token_days)
        return await self.wa.send_cta(ph, text, f"₹{rupees(charge)} Pay karein", self.link(f"/pay/{tok}"),
                                      f"{keybase}-pay", meta)

    # ---------------------------------------------------------------- receipts (state machine)
    def receipt_ref(self, shop_id: str, seq: int):
        return self.shop(shop_id).collection("receipts").document(f"{int(seq):08d}")

    async def _receipt_created(self, shop_id: str, e: dict, wamid: str | None) -> None:
        at = self.now()
        try:
            await self.receipt_ref(shop_id, e["seq"]).create({
                "seq": e["seq"], "customer_id": e["customer_id"], "amount_paise": e["amount_paise"],
                "item": e.get("item") or "", "committed_at": e["committed_at"], "wamid": wamid, "sent_at": at,
                "state": "PENDING", "state_history": [{"at": at, "actor": "system", "from": None, "to": "PENDING"}]})
        except gexc.AlreadyExists:
            pass

    async def _transition(self, shop_id: str, cus: str, seq: int, allowed: tuple[str, ...], to: str,
                          actor: str, at: datetime) -> dict | None:
        """Move one receipt's state once (double tap / retried webhook = one effect), append to its
        state_history and write an event row, all in one transaction. The ledger is never touched."""
        sref = self.shop(shop_id)
        ref = self.receipt_ref(shop_id, seq)
        from google.cloud import firestore

        @firestore.async_transactional
        async def run(tx):
            s = await ref.get(transaction=tx)
            d = s.to_dict() if s.exists else None
            if not d or d.get("customer_id") != cus or d.get("state") not in allowed:
                return None
            frm = d["state"]
            step = {"at": at, "actor": actor, "from": frm, "to": to}
            tx.update(ref, {"state": to, "state_history": firestore.ArrayUnion([step])})
            tx.create(sref.collection("events").document(f"r{int(seq):08d}-{to}"),
                      {"kind": "receipt", "seq": int(seq), "customer_id": cus, **step})
            return {**d, "state": to}
        try:
            return await run(self.db.transaction())
        except gexc.AlreadyExists:
            return None

    async def _receipt(self, shop_id: str, seq: int) -> dict | None:
        s = await self.receipt_ref(shop_id, seq).get()
        return s.to_dict() if s.exists else None

    # ---------------------------------------------------------------- Flow A: acknowledgement
    async def _recent_pending(self, shop_id: str, cus: str) -> list[dict]:
        out = []
        q = self.shop(shop_id).collection("receipts").where(filter=FieldFilter("customer_id", "==", cus))
        async for s in q.stream():
            d = s.to_dict()
            if d.get("state") == "PENDING":
                out.append(d)
        return sorted(out, key=lambda x: -x["seq"])

    async def _typed(self, shop_id: str, cus: str, action: str, at: datetime):
        """A typed reply has no context (flow.md A2): exactly one PENDING receipt -> act on it; several ->
        a reply list of the pending receipts (time · item · ₹) and act only on the row picked."""
        pend = await self._recent_pending(shop_id, cus)
        if not pend:
            return None
        if len(pend) == 1:
            return await (self.dispute if action == "dis" else self.acknowledge)(shop_id, cus, pend[0]["seq"], at)
        c = await self._cus(shop_id, cus)
        rows = [(f"{action}:{r['seq']}", f"{self._when(r['committed_at'])} · ₹{rupees(r['amount_paise'])}"[:24],
                 f"{r.get('item') or ''} ₹{rupees(r['amount_paise'])}") for r in pend[:10]]
        q = "Kaunsi entry galat hai?" if action == "dis" else "Kaunsi entry sahi hai?"
        await self.wa.send_list(c.get("phone_e164", ""), q, "Entry chunein", rows,
                                f"pick-{shop_id}-{cus}-{action}-{int(at.timestamp())}",
                                {"shop_id": shop_id, "customer_id": cus, "purpose": "pick"})
        return None

    async def handle_customer_reply(self, shop_id: str, cus: str, received_at: datetime):
        """Typed NAHI / galat without context."""
        return await self._typed(shop_id, cus, "dis", received_at)

    async def acknowledge(self, shop_id: str, cus: str, seq: int | None, at: datetime):
        """flow.md A1: ACKNOWLEDGED once, then thanks + Pay for the payable amount only; other PENDING
        receipts are listed in one line each, never billed."""
        r = await self._transition(shop_id, cus, seq, ("PENDING",), "ACKNOWLEDGED", "customer", at) if seq else None
        if not r:
            return None
        c = await self._cus(shop_id, cus)
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "ack_followup"}
        return await self._pay_prompt(shop_id, cus, f"Dhanyavaad {c.get('name', '')} ji, {self._what(r)} confirm ho gayi. "
                                      "Abhi {payable} baaki hai.", f"ack-{shop_id}-{seq}", meta, skip=seq)

    # ---------------------------------------------------------------- Flow C: dispute
    async def dispute(self, shop_id: str, cus: str, seq: int | None, at: datetime):
        """flow.md C1: DISPUTED (held aside, no ledger change), then the proof exchange + 2 buttons."""
        if not seq or not await self._transition(shop_id, cus, seq, ("PENDING",), "DISPUTED", "customer", at):
            return None
        try:
            await self.send_dispute_proof(shop_id, cus, seq)
        except Exception:                                           # noqa: BLE001  the dispute is saved either way
            log.exception("dispute proof send failed")
        return seq

    async def exchange_clip(self, shop_id: str, e: dict) -> bytes | None:
        """Shopkeeper clip + 0.4 s tone + customer clip for this entry as one Ogg/Opus voice note, cached in
        the clip store by hash (noted on the receipt record; the chain covers the originals)."""
        if not self.clips:
            return None
        r = await self._receipt(shop_id, e["seq"]) or {}
        if r.get("exchange_clip_sha256"):
            data = await self.clips.get(shop_id, r["exchange_clip_sha256"])
            if data:
                return data
        owner = await self.clips.get(shop_id, e["owner_clip_sha256"]) if e.get("owner_clip_sha256") else None
        cust = None
        if e.get("proof_status") == "CONFIRMED" and e.get("customer_clip_sha256"):
            cust = await self.clips.get(shop_id, e["customer_clip_sha256"])
        joined = await join_exchange(owner, cust)
        if joined:
            ref = await self.clips.put(shop_id, joined, "audio/ogg")
            await self.receipt_ref(shop_id, e["seq"]).update({"exchange_clip_sha256": ref.sha256})
        return joined

    async def send_dispute_proof(self, shop_id: str, cus: str, seq: int):
        """A clip goes only to the customer it belongs to: entry.customer_id == the sender, phone from that
        customer's own record."""
        e = await self._entry(shop_id, seq)
        c = await self._cus(shop_id, cus)
        if not e or e.get("customer_id") != cus or not c.get("phone_e164"):
            return NotFound("entry")
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "dispute_proof"}
        base = f"disp-{shop_id}-{seq}"
        voice = await self.exchange_clip(shop_id, e)
        if voice:
            await self.wa.send_audio(c["phone_e164"], voice, "audio/ogg", f"{base}-audio", meta)
        w = cap(self._when(e["committed_at"]))
        d = await self.due(shop_id, cus)
        owner = await self._owner(shop_id)
        if e.get("proof_status") == "CONFIRMED" and e.get("customer_clip_sha256"):
            head = f"{w} baje {owner} ne kaha \"{await self._readback(shop_id, e)}\", aur aapne confirm kiya tha."
        else:
            head = f"{cap(self._what(e))}: is entry ka aapki taraf se voice confirmation nahi hai."
        text = (f"{head} Abhi ₹{rupees(max(d.payable, 0))} baaki hai (₹{rupees(d.disputed)} vivaad mein).\n\n"
                "Ise sunkar kya ye entry sahi lagti hai?")
        # Meta caps a reply-button title at 20 characters ("Gupta ji se baat" = 16; see _talk_button).
        return await self.wa.send_buttons(c["phone_e164"], text,
                                          [(f"res:{seq}", "Haan, sahi hai"), (f"esc:{seq}", self._talk_button(owner))],
                                          f"{base}-ask", meta)

    async def _readback(self, shop_id: str, e: dict) -> str:
        if e.get("proposal_id"):
            p = await self.shop(shop_id).collection("proposals").document(e["proposal_id"]).get()
            if p.exists and p.to_dict().get("readback_text"):
                return p.to_dict()["readback_text"]
        return f"₹{rupees(e['amount_paise'])} {e.get('item', '')}".strip()

    async def resolve_by_customer(self, shop_id: str, cus: str, seq: int | None, at: datetime):
        """flow.md C2: after the proof, "Haan, sahi hai" -> RESOLVED_BY_CUSTOMER, back in payable, new receipt."""
        r = await self._transition(shop_id, cus, seq, ("DISPUTED",), "RESOLVED_BY_CUSTOMER", "customer", at) if seq else None
        if not r:
            return None
        c = await self._cus(shop_id, cus)
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "resolved"}
        return await self._pay_prompt(shop_id, cus, f"Shukriya {c.get('name', '')} ji, {self._what(r)} aapne sahi maani. "
                                      "Abhi {payable} baaki hai.", f"res-{shop_id}-{seq}", meta, skip=seq)

    async def escalate(self, shop_id: str, cus: str, seq: int | None, at: datetime):
        """flow.md C3: ESCALATED; one polite message. The disputed amount waits for the owner, but the rest is
        billed now: the message carries a Pay button for the payable amount (if any)."""
        r = await self._transition(shop_id, cus, seq, ("DISPUTED",), "ESCALATED", "customer", at) if seq else None
        if not r:
            return None
        d = await self.due(shop_id, cus)
        head = (f"Koi baat nahi. Humne {await self._owner(shop_id)} ko bata diya hai, wo jald aapse baat karenge. Tab tak ye "
                f"₹{rupees(r['amount_paise'])} aapke baaki mein nahi joda gaya hai.")
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "escalated"}
        if d.payable > 0:
            head += " Baaki {payable} abhi de sakte hain."
        return await self._pay_prompt(shop_id, cus, head, f"esc-{shop_id}-{seq}", meta, skip=seq)

    async def escalated(self, shop_id: str) -> list[dict]:
        out = []
        q = self.shop(shop_id).collection("receipts").where(filter=FieldFilter("state", "==", "ESCALATED"))
        async for s in q.stream():
            r = s.to_dict()
            c = await self._cus(shop_id, r["customer_id"])
            out.append({"seq": r["seq"], "customer_id": r["customer_id"], "name": c.get("name", ""),
                        "amount_paise": r["amount_paise"], "item": r.get("item", ""),
                        "exchange_clip_sha256": r.get("exchange_clip_sha256"),
                        "text": f"{c.get('name', '')} ji ko {self._what(r)} par aapatti hai. Baat karke theek karein."})
        return sorted(out, key=lambda x: x["seq"])

    async def owner_decides(self, ledger, shop_id: str, seq: int, correct: bool) -> dict:
        """Owner card (flow.md C3): [Entry sahi hai] -> RESOLVED_BY_OWNER + receipt with Pay; [Entry galat thi]
        -> REVERSAL entry + apology. A second tap finds the state changed and does nothing."""
        r = await self._receipt(shop_id, seq)
        if not r:
            return {"status": 404, "error": "receipt"}
        cus, at = r["customer_id"], self.now()
        meta = {"shop_id": shop_id, "customer_id": cus, "seq": seq, "purpose": "owner_decision"}
        what = self._what(r)
        if correct:
            if not await self._transition(shop_id, cus, seq, ("ESCALATED",), "RESOLVED_BY_OWNER", "owner", at):
                return {"status": 200, "duplicate": True, "outcome": str(r.get("state")).lower()}
            await self._pay_prompt(shop_id, cus, f"{await self._owner(shop_id)} se baat ke baad {what} sahi maani gayi. Abhi {{payable}} baaki hai.",
                                   f"own-{shop_id}-{seq}", meta, skip=seq)
            return {"status": 200, "outcome": "resolved_by_owner", "text": "Entry sahi maani gayi."}
        rev = await ledger.reverse_entry(shop_id, seq, at, receipt_ref=self.receipt_ref(shop_id, seq))
        if not isinstance(rev, Ok):
            return {"status": 200, "duplicate": True, "outcome": str(r.get("state")).lower()}
        c = await self._cus(shop_id, cus)
        if c.get("phone_e164"):
            d = await self.due(shop_id, cus)
            await self.wa.send_text(c["phone_e164"], f"{cap(what)} hata di gayi. Abhi ₹{rupees(max(d.payable, 0))} "
                                    "baaki hai. Takleef ke liye maafi.", f"rev-{shop_id}-{seq}", meta)
        return {"status": 200, "outcome": "reversed", "reversal_seq": rev.value["seq"], "text": "Entry hata di gayi."}

    # ---------------------------------------------------------------- Flow B: Pay link -> screenshot
    async def pay_opened(self, tok: str, t: dict) -> bool:
        """flow.md B1: /pay/{token} opened -> log pay_link_opened once, ask for the screenshot 90 s later
        (Cloud Task). If the link is never opened, nothing is sent."""
        ref = self.db.collection("pay_tokens").document(tok)
        now = self.now()
        from google.cloud import firestore

        @firestore.async_transactional
        async def run(tx):
            s = await ref.get(transaction=tx)
            if not s.exists or s.to_dict().get("opened_at"):
                return False
            tx.update(ref, {"opened_at": now})
            tx.create(self.shop(t["shop_id"]).collection("events").document(f"pay-{tok[:16]}"),
                      {"kind": "pay_link_opened", "actor": "customer", "at": now, "customer_id": t["customer_id"],
                       "amount_paise": int(t["amount_paise"])})
            return True
        try:
            if not await run(self.db.transaction()):
                return False
        except gexc.AlreadyExists:
            return False
        shop_id, cus = t["shop_id"], t["customer_id"]
        await self.customer(shop_id, cus).set({"pay_opened_at": now, "pay_opened_amount_paise": int(t["amount_paise"]),
                                               "pay_token": tok}, merge=True)
        import json
        body = json.dumps({"shop_id": shop_id, "customer_id": cus, "token": tok}).encode()
        try:
            await self.enqueuer.enqueue("shot-" + hashlib.sha256(tok.encode()).hexdigest()[:28],
                                        self.link("/internal/tasks/screenshot-ask"), body,
                                        now + timedelta(seconds=self.cfg.screenshot_ask_delay_s))
        except Exception:                                           # noqa: BLE001  the page must still redirect
            log.exception("screenshot task not enqueued")
        # Nudges if no screenshot arrives: one after 2 h, one the next day at 11:00 IST (max 2 per link).
        h = hashlib.sha256(tok.encode()).hexdigest()[:26]
        day2 = (now.astimezone(IST) + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        if day2 - now < timedelta(hours=3):
            day2 += timedelta(days=1)
        when2 = now + timedelta(seconds=self.cfg.nudge2_delay_s) if self.cfg.nudge2_delay_s > 0 else day2.astimezone(timezone.utc)
        for n, when in ((1, now + timedelta(seconds=self.cfg.nudge1_delay_s)), (2, when2)):
            try:
                await self.enqueuer.enqueue(f"nudge{n}-{h}", self.link("/internal/tasks/pay-nudge"),
                                            json.dumps({"shop_id": shop_id, "customer_id": cus, "token": tok, "n": n}).encode(),
                                            when)
            except Exception:                                       # noqa: BLE001
                log.exception("nudge %d not enqueued", n)
        return True

    async def pay_nudge(self, shop_id: str, cus: str, tok: str, n: int):
        """Cloud Task: a reminder to send the screenshot. Cancelled (sends nothing) once a screenshot or a payment
        arrived after the link was opened, or nothing is payable. Template outside the 24 h window."""
        t = (await self.db.collection("pay_tokens").document(tok).get()).to_dict() or {}
        opened = t.get("opened_at")
        if not isinstance(opened, datetime) or t.get("customer_id") != cus:
            return Refused("not_opened")
        c = await self._cus(shop_id, cus)
        if not c.get("phone_e164"):
            return Refused("no_phone")
        last = c.get("last_screenshot_at")
        if isinstance(last, datetime) and last >= opened:
            return Refused("screenshot_received")
        async for s in self.shop(shop_id).collection("entries").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            e = s.to_dict()
            if e.get("type") == "PAYMENT" and isinstance(e.get("committed_at"), datetime) and e["committed_at"] >= opened:
                return Refused("paid")
        d = await self.due(shop_id, cus)
        if d.payable <= 0:
            return Refused("nothing_due")
        amount, url = int(t["amount_paise"]), self.link(f"/pay/{tok}")
        key, meta = f"nudge{int(n)}-{tok[:20]}", {"shop_id": shop_id, "customer_id": cus, "purpose": "pay_nudge"}
        if self._window_open(c):
            return await self.wa.send_cta(c["phone_e164"], f"Namaste {c.get('name', '')} ji, payment ho gaya ho to UPI app ka "
                                          f"screenshot yahan bhejein. Abhi ₹{rupees(d.payable)} baaki hai.",
                                          f"₹{rupees(amount)} Pay karein", url, key, meta)
        shop = (await self.shop(shop_id).get()).to_dict() or {}
        return await self.wa.send_template(c["phone_e164"], self.cfg.wa_template_reminder,
                                           [c.get("name", ""), shop.get("name") or self.cfg.upi_payee_name,
                                            rupees(amount), url], key, meta)

    async def screenshot_ask(self, shop_id: str, cus: str, tok: str):
        """flow.md B2, the Cloud Task 90 s after the link opened: once per link."""
        c = await self._cus(shop_id, cus)
        if not c.get("phone_e164"):
            return Refused("no_phone")
        if not self._window_open(c):
            return Refused("no_window")
        return await self.wa.send_buttons(c["phone_e164"], "Payment ho gaya ho to UPI app ka screenshot yahan bhejein.",
                                          [("paid:0", "Maine pay kar diya")], f"shotask-{tok[:20]}",
                                          {"shop_id": shop_id, "customer_id": cus, "purpose": "screenshot_ask"})

    async def ask_screenshot(self, shop_id: str, cus: str, m: dict | None = None):
        """[Maine pay kar diya] without an image. Every tap gets the reply; a double tap on the same message
        (same context, within 10 minutes) gets it once. (Bug 6 Dec 13:11: a key per link-open made a later
        tap a silent duplicate.)"""
        c = await self._cus(shop_id, cus)
        m = m or {}
        ctx = (m.get("context") or {}).get("id")
        tag = f"{ctx}-{int(self.now().timestamp()) // 600}" if ctx else (m.get("id") or str(self.now().timestamp()))
        key = f"shotplease-{shop_id}-{cus}-{tag}"
        return await self.wa.send_text(c.get("phone_e164", ""), "Kripya UPI app ka payment screenshot bhejein.", key,
                                       {"shop_id": shop_id, "customer_id": cus, "purpose": "screenshot_please"})

    def claim_ref(self, shop_id: str, check_id: str):
        return self.shop(shop_id).collection("payment_claims").document(check_id)

    async def _recent_links(self, shop_id: str, cus: str, now: datetime) -> list[dict]:
        """Pay links (Pay buttons and reminders) for this customer created in the last 7 days, newest first."""
        out = []
        q = self.db.collection("pay_tokens").where(filter=FieldFilter("customer_id", "==", cus))
        async for s in q.stream():
            d = s.to_dict()
            if d.get("shop_id") == shop_id and isinstance(d.get("created_at"), datetime) \
                    and now - d["created_at"] <= timedelta(days=self.cfg.recent_link_days):
                out.append({**d, "token": s.id})
        return sorted(out, key=lambda d: d["created_at"], reverse=True)

    async def handle_screenshot(self, shop_id: str, cus: str, m: dict, now: datetime):
        """flow.md B3-B5 (rev. 6 Dec): a payment screenshot is accepted ANY time the customer has a payable
        balance and a Pay link or reminder from the last 7 days. The model reads it; code checks it. All pass
        -> PAYMENT entry (owner can Undo). Anything else -> owner review, no ledger change. Every image gets
        a reply within seconds (the webhook is push)."""
        import time as _time
        from app.ledger.hashing import sha256_bytes
        from app.ledger.store import Ledger
        from app.notifier import payproof
        c = await self._cus(shop_id, cus)
        meta = {"shop_id": shop_id, "customer_id": cus, "purpose": "payment_check"}
        kind = m.get("type")
        part = m.get(kind) or {}
        if kind == "document" and not str(part.get("mime_type") or "").lower().startswith("image/"):
            return await self.wa.send_text(c["phone_e164"], "Kripya payment ka screenshot photo ki tarah bhejein "
                                           "(document nahi).", f"photo-please-{m['id']}", meta)
        sref = self.shop(shop_id)
        await self.customer(shop_id, cus).set({"last_screenshot_at": now}, merge=True)   # cancels pay nudges
        links = await self._recent_links(shop_id, cus, now)
        due = await self.due(shop_id, cus)
        media = await self.wa.download_media(part.get("id", ""))
        fields, sha, mime = None, None, None
        if media:
            data, mime = media
            sha = sha256_bytes(data)
            if self.clips:
                await asyncio.to_thread(self.clips.backend.put_if_absent, f"{shop_id}/screenshots/{sha}", data, mime)
            if self.reader:
                fields = await self.reader.read(data, mime, _time.monotonic() + 12)
        seen = (fields or {}).get("amount_inr")
        amounts = [int(x["amount_paise"]) for x in links]
        expected = next((a for a in amounts if isinstance(seen, (int, float)) and round(seen * 100) == a),
                        amounts[0] if amounts else max(due.payable, 0))
        utr = re.sub(r"[^A-Za-z0-9]", "", str((fields or {}).get("utr_or_txn_id") or ""))
        utr_ref = sref.collection("used_utrs").document(utr) if payproof.utr_ok(utr) else None
        img_ref = sref.collection("used_images").document(sha) if sha else None
        shop = (await sref.get()).to_dict() or {}
        if due.payable <= 0:
            failures = ["nothing_due"]
        elif not links:
            failures = ["no_link"]
        elif not media:
            failures = ["unreadable"]
        else:
            failures = payproof.check(
                fields, vpa=shop.get("vpa") or self.cfg.upi_vpa, amount_paise=expected,
                payee_names=shop.get("payee_bank_names") or [],
                opened_at=links[-1]["created_at"], now=now, max_age=timedelta(days=self.cfg.recent_link_days),
                utr_used=bool(utr_ref and (await utr_ref.get()).exists),
                image_used=bool(img_ref and (await img_ref.get()).exists))
        doc = {"customer_id": cus, "customer_name": c.get("name", ""), "expected_paise": expected, "fields": fields,
               "checks_failed": failures, "image_sha256": sha, "image_mime": mime, "utr": utr or None, "created_at": now,
               "message_id": m["id"], "pay_token": links[0]["token"] if links else None}
        ref = self.claim_ref(shop_id, m["id"])
        ev_ref = sref.collection("events")
        owner = await self._owner(shop_id)
        if not failures and self.cfg.auto_accept_payments:
            def extra(seq):
                return [(ref, {**doc, "state": "AUTO_ACCEPTED", "decision": "auto_accepted", "decided_by": "system",
                               "entry_seq": seq, "amount_paise": expected}),
                        (ev_ref.document(f"pay-{m['id'][-20:]}-AUTO"),
                         {"kind": "payment", "to": "AUTO_ACCEPTED", "actor": "system", "at": now, "customer_id": cus,
                          "entry_seq": seq})]
            r = await Ledger(self.db, self.cfg, now=self.now).commit_payment(
                shop_id, cus, expected, "screenshot_verified", sha, {"image_sha256": sha, "fields": fields}, now,
                guards=[g for g in (utr_ref, img_ref) if g is not None], extra=extra)
            if isinstance(r, Ok):
                return await self.wa.send_text(c["phone_e164"], f"Payment mil gaya, dhanyavaad {c.get('name', '')} ji! "
                                               f"Aapka khata ab ₹{rupees(max(r.value['balance_paise'], 0))} hai.",
                                               f"paid-{m['id']}", meta)
            doc["checks_failed"] = failures = ["txn_id_reused"]          # lost a reuse race
        # Default: the owner verifies every payment. The checks are hints on the owner's card.
        batch = self.db.batch()                                          # claim + event row: one atomic write
        batch.set(ref, {**doc, "state": "REVIEW"})
        batch.set(ev_ref.document(f"pay-{m['id'][-20:]}-REVIEW"),
                  {"kind": "payment", "to": "REVIEW", "actor": "system", "at": now, "customer_id": cus,
                   "checks_failed": failures})
        await batch.commit()
        text = (FALLBACK_TEXT.format(owner=owner) if failures and failures[0] in ("nothing_due", "no_link")
                else f"Shukriya {c.get('name', '')} ji! {owner} payment check karke aapko confirm karenge.")
        return await self.wa.send_text(c["phone_e164"], text, f"review-{m['id']}", meta)

    async def payment_cards(self, shop_id: str) -> list[dict]:
        """Owner cards (flow.md section 8): "Payment verified" with Undo, "Payment check" with Accept/Reject."""
        from app.notifier.payproof import REASON_TEXT
        out = []
        q = self.shop(shop_id).collection("payment_claims").where(
            filter=FieldFilter("state", "in", ["AUTO_ACCEPTED", "REVIEW"]))
        async for s in q.stream():
            d = s.to_dict()
            f = d.get("fields") or {}
            seen = f.get("amount_inr")
            seen_txt = f"₹{rupees(round(seen * 100))}" if isinstance(seen, (int, float)) else "₹?"
            exp_txt = f"₹{rupees(d.get('expected_paise', 0))}"
            if d["state"] == "AUTO_ACCEPTED":
                text = f"₹{rupees(d['amount_paise'])} ka payment screenshot se verify hua (UTR …{(d.get('utr') or '')[-4:]})"
            elif not d.get("checks_failed"):
                text = (f"Payment check karein: {d.get('customer_name', '')} ji ne {seen_txt} ka screenshot bheja. "
                        "Checks theek: UPI id, amount, time, naya UTR. Apne bank app mein dekh kar Accept karein.")
            else:
                why = []
                for x in d.get("checks_failed", []):
                    if x == "amount":
                        why.append(f"amount ({seen_txt} vs {exp_txt})")
                    elif x == "payee":
                        why.append(f"UPI id ({f.get('payee_vpa') or f.get('payee_name') or '?'})")
                    else:
                        why.append(REASON_TEXT.get(x, x))
                text = f"Payment check karein: {d.get('customer_name', '')} ji ne {seen_txt} ka screenshot bheja. Mismatch: {', '.join(why)}."
            out.append({"id": s.id, "state": d["state"], "text": text, "has_image": bool(d.get("image_sha256")),
                        "customer_name": d.get("customer_name", ""), "expected_paise": d.get("expected_paise", 0),
                        "fields": {k: f.get(k) for k in ("payee_vpa", "payee_name", "amount_inr", "status", "utr_or_txn_id",
                                                         "datetime", "app")},
                        "checks_failed": d.get("checks_failed", []),
                        "customer_id": d["customer_id"], "created_at": d["created_at"].isoformat()})
        return sorted(out, key=lambda x: x["created_at"])

    async def timeline(self, shop_id: str, cus: str) -> dict:
        """Owner dashboard: one customer's whole history. Ledger entries (with receipt state and payment
        source), every payment screenshot claim (any state, with the read fields and the checks) and the
        event rows. Demo scale: filter in code, no composite index."""
        def iso(v):
            return v.astimezone(timezone.utc).isoformat() if isinstance(v, datetime) else v
        sref = self.shop(shop_id)
        receipts = {}
        async for r in sref.collection("receipts").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            d = r.to_dict()
            receipts[int(d["seq"])] = {"state": d.get("state"),
                                       "history": [{"to": h.get("to") or h.get("state"), "actor": h.get("actor"),
                                                    "at": iso(h.get("at"))} for h in d.get("state_history") or []]}
        claims = []
        async for s in sref.collection("payment_claims").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            d = s.to_dict()
            f = d.get("fields") or {}
            claims.append({"id": s.id, "state": d.get("state"), "created_at": iso(d.get("created_at")),
                           "decided_at": iso(d.get("decided_at")), "decided_by": d.get("decided_by"),
                           "expected_paise": d.get("expected_paise", 0), "amount_paise": d.get("amount_paise"),
                           "entry_seq": d.get("entry_seq"), "checks_failed": d.get("checks_failed", []),
                           "has_image": bool(d.get("image_sha256")),
                           "fields": {k: f.get(k) for k in ("payee_vpa", "payee_name", "amount_inr", "status",
                                                            "utr_or_txn_id", "datetime", "app")}})
        claim_of = {c["entry_seq"]: c["id"] for c in claims if c.get("entry_seq")}
        entries = []
        async for s in sref.collection("entries").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            e = s.to_dict()
            rc = receipts.get(int(e["seq"])) or {}
            entries.append({"seq": e["seq"], "type": e.get("type"), "item": e.get("item", ""),
                            "amount_paise": e.get("amount_paise", 0), "committed_at": iso(e.get("committed_at")),
                            "source": e.get("source") or ("voice" if e.get("type") == "CREDIT" else None),
                            "proof_status": e.get("proof_status"), "receipt_state": rc.get("state"),
                            "receipt_history": rc.get("history", []), "claim_id": claim_of.get(e["seq"]),
                            "reverses_seq": e.get("reverses_seq"), "entry_hash": e.get("entry_hash")})
        events = []
        async for s in sref.collection("events").where(filter=FieldFilter("customer_id", "==", cus)).stream():
            d = s.to_dict()
            events.append({"id": s.id, "kind": d.get("kind"), "to": d.get("to"), "actor": d.get("actor"),
                           "at": iso(d.get("at"))})
        c = await self._cus(shop_id, cus)
        due = await self.due(shop_id, cus)
        return {"customer_id": cus, "name": c.get("name", ""), "balance_paise": c.get("balance_paise", 0),
                "payable_paise": due.payable, "disputed_paise": due.disputed,
                "pending_paise": sum(x["amount_paise"] for x in due.pending),
                "entries": sorted(entries, key=lambda x: x["seq"], reverse=True),
                "claims": sorted(claims, key=lambda x: x["created_at"] or "", reverse=True),
                "events": sorted(events, key=lambda x: x["at"] or "", reverse=True)}

    async def payment_image(self, shop_id: str, check_id: str) -> tuple[bytes, str] | None:
        s = await self.claim_ref(shop_id, check_id).get()
        d = s.to_dict() if s.exists else {}
        if not d.get("image_sha256") or not self.clips:
            return None
        data = await asyncio.to_thread(self.clips.backend.get, f"{shop_id}/screenshots/{d['image_sha256']}")
        return (data, d.get("image_mime") or "image/jpeg") if data else None

    async def decide_payment(self, shop_id: str, check_id: str, yes: bool) -> dict:
        """REVIEW: yes = Accept (PAYMENT entry for the screenshot amount), no = Reject.
        AUTO_ACCEPTED: no = Undo (REVERSAL entry), yes = keep (card closes). Once only."""
        from app.ledger.store import Ledger
        ref = self.claim_ref(shop_id, check_id)
        now = self.now()
        from google.cloud import firestore
        moves = {("REVIEW", True): "ACCEPTED", ("REVIEW", False): "REJECTED",
                 ("AUTO_ACCEPTED", False): "UNDONE", ("AUTO_ACCEPTED", True): "KEPT"}

        @firestore.async_transactional
        async def run(tx):
            s = await ref.get(transaction=tx)
            if not s.exists:
                return None
            d = s.to_dict()
            to = moves.get((d.get("state"), yes))
            if not to:
                return ("dup", d)
            tx.update(ref, {"state": to, "decision": to.lower(), "decided_at": now, "decided_by": "owner"})
            tx.create(self.shop(shop_id).collection("events").document(f"pay-{check_id[-20:]}-{to}"),
                      {"kind": "payment", "to": to, "actor": "owner", "at": now, "customer_id": d["customer_id"]})
            return (to, d)
        try:
            r = await run(self.db.transaction())
        except gexc.AlreadyExists:
            r = ("dup", {})
        if r is None:
            return {"status": 404, "error": "payment_claim"}
        to, d = r
        if to == "dup":
            return {"status": 200, "duplicate": True, "outcome": str(d.get("state")).lower()}
        cus = d["customer_id"]
        c = await self._cus(shop_id, cus)
        meta = {"shop_id": shop_id, "customer_id": cus, "purpose": "payment_decision"}
        ledger = Ledger(self.db, self.cfg, now=self.now)
        if to == "ACCEPTED":
            seen = (d.get("fields") or {}).get("amount_inr")
            amt = round(seen * 100) if isinstance(seen, (int, float)) and seen > 0 else int(d.get("expected_paise", 0))
            # Mark the UTR and image as used (only those not used yet: the owner may accept despite a hint).
            sref = self.shop(shop_id)
            guards = [g for g in (sref.collection("used_utrs").document(d["utr"]) if d.get("utr") else None,
                                  sref.collection("used_images").document(d["image_sha256"]) if d.get("image_sha256") else None)
                      if g is not None and not (await g.get()).exists]
            p = await ledger.commit_payment(shop_id, cus, amt, "owner_accepted", d.get("image_sha256") or check_id,
                                            {"image_sha256": d.get("image_sha256"), "fields": d.get("fields")}, now,
                                            guards=guards)
            if not isinstance(p, Ok) and guards:                    # lost a race on a guard: still record it
                p = await ledger.commit_payment(shop_id, cus, amt, "owner_accepted", d.get("image_sha256") or check_id,
                                                {"image_sha256": d.get("image_sha256"), "fields": d.get("fields")}, now)
            if isinstance(p, Ok):
                await ref.update({"entry_seq": p.value["entry"]["seq"], "amount_paise": amt})
                await self.wa.send_text(c.get("phone_e164", ""), f"{await self._owner(shop_id)} ne ₹{rupees(amt)} ka payment "
                                        f"confirm kar diya. Aapka khata ab ₹{rupees(max(p.value['balance_paise'], 0))} hai. "
                                        f"Dhanyavaad {c.get('name', '')} ji!", f"acc-{check_id}", meta)
            return {"status": 200, "outcome": "accepted", "text": "Payment likh diya."}
        if to == "REJECTED":
            await self.wa.send_text(c.get("phone_e164", ""), f"{c.get('name', '')} ji, {await self._owner(shop_id)} ko ye "
                                    "payment abhi account mein nahi dikha. Kripya unse ek baar baat karein.",
                                    f"rej-{check_id}", meta)
            return {"status": 200, "outcome": "rejected", "text": "Theek hai, payment nahi likha."}
        if to == "UNDONE":
            u = await ledger.undo_payment(shop_id, int(d["entry_seq"]), now)
            if isinstance(u, Ok):
                due = await self.due(shop_id, cus)
                await self.wa.send_text(c.get("phone_e164", ""), f"Maaf kijiye {c.get('name', '')} ji, ₹{rupees(d['amount_paise'])} "
                                        f"ka payment abhi confirm nahi ho paya. {await self._owner(shop_id)} aapse baat karenge. Abhi "
                                        f"₹{rupees(max(due.payable, 0))} baaki hai.", f"undo-{check_id}", meta)
            return {"status": 200, "outcome": "undone", "text": "Payment hata diya."}
        return {"status": 200, "outcome": "kept"}


TARGET = {"ack": "ACKNOWLEDGED", "dis": "DISPUTED", "res": "RESOLVED_BY_CUSTOMER", "esc": "ESCALATED"}
BILLED = ("ACKNOWLEDGED", "RESOLVED_BY_CUSTOMER", "RESOLVED_BY_OWNER")
HELD = ("DISPUTED", "ESCALATED")
STATE_LABEL = {"PENDING": "pending", "ACKNOWLEDGED": "confirmed", "DISPUTED": "vivaad mein", "ESCALATED": "vivaad mein",
               "RESOLVED_BY_CUSTOMER": "resolved", "RESOLVED_BY_OWNER": "resolved", "REVERSED": "hata di gayi"}


def cap(s: str) -> str:
    return s[:1].upper() + s[1:]


@dataclass
class Due:
    payable: int
    disputed: int
    pending: list
    total: int = 0


DISPUTE_WORDS = {"NAHI", "NAHIN", "NO", "GALAT", "GALAT HAI", "GALAT H", "GALAT HE"}
ACK_WORDS = {"HAAN", "HAN", "HA", "HAA", "HAAN JI", "HA JI", "YES", "OK", "OKAY", "SAHI", "SAHI HAI", "SAHI H", "SAHI HE",
             "HA SAHI", "HA SAHI H", "HA SAHI HAI", "HAAN SAHI", "HAAN SAHI HAI", "HAAN SAHI H", "THEEK HAI", "THIK HAI",
             "THEEK H", "THIK H"}
PAID_WORDS = {"MAINE PAY KAR DIYA", "PAY KAR DIYA", "DE DIYA", "MAINE DE DIYA"}
ACTIONS = ("ack", "dis", "paid", "res", "esc")


def classify_reply(m: dict) -> tuple[str | None, int | None, str | None]:
    """-> (action, seq, context wamid). Our ids: "ack:12", "dis:12", "res:12", "esc:12", "paid:0".
    Shapes (Meta webhook reference): interactive.button_reply {id, title}, interactive.list_reply
    {id, title, description}, template quick reply button {payload, text}, text.body; context.id is
    the message the reply belongs to."""
    t = m.get("type")
    ctx = (m.get("context") or {}).get("id")
    rid, words = "", ""
    if t == "interactive":
        i = m.get("interactive") or {}
        br = i.get("button_reply") or i.get("list_reply") or {}
        rid, words = br.get("id") or "", br.get("title") or ""
        if i.get("type") == "list_reply":
            ctx = None                              # the list names the entry in the row id itself
    elif t == "button":
        b = m.get("button") or {}
        rid, words = b.get("payload") or "", b.get("text") or ""
    elif t == "text":
        words = (m.get("text") or {}).get("body") or ""
        ctx = None
    kind, _, num = rid.partition(":")
    if kind in ACTIONS:
        return kind, (int(num) if num.isdigit() and int(num) > 0 else None), (ctx if kind in ("ack", "dis") else None)
    w = " ".join(words.upper().replace(".", " ").replace("!", " ").replace(",", " ").split())
    if w in DISPUTE_WORDS:
        return "dis", None, ctx
    if w in ACK_WORDS:
        return "ack", None, ctx
    if w in PAID_WORDS:
        return "paid", None, None
    return None, None, None

"""Ledger core: proposals, the commit transaction, the hash chain, balances.

This is the only module that writes money. Every write that matters happens inside
one Firestore transaction (LLD section 6, step 4 = the acknowledgement boundary).
No transaction is ever open across a model, TTS or WhatsApp call.

Paths (LLD section 4):
  shops/{shop}                      head_seq, head_hash, open_proposal_id
  shops/{shop}/customers/{cus}      balance_paise, open_credits, last_seq
  shops/{shop}/proposals/{prp}
  shops/{shop}/entries/{seq:08d}    created with create(): a seq can't be overwritten
  shops/{shop}/used_clips/{sha256}  created with create(): one clip backs one entry
  outbox/{id}
  receipts/{shop}_{op_id}           marked DONE in the same transaction
"""
from __future__ import annotations

import asyncio
import hashlib
import random
import secrets
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from google.api_core import exceptions as gexc
from google.cloud import firestore

from app.config import Settings, settings as default_settings
from app.gateway.receipts import Receipts
from app.ledger import speech
from app.ledger.guard import ProposalArgs, check, clamp_confidence
from app.ledger.items import normalize_item
from app.ledger.hashing import GENESIS_HASH, entry_hash
from app.results import (Clarify, Committed, Conflict, Invalid, NotFound, Ok, Rejected, Retry,
                         Unavailable)
from app.verifier.schema import Verdict

IST = timezone(timedelta(hours=5, minutes=30))
OPEN_STATES = ("AWAITING_CONFIRMATION", "AWAITING_OWNER")


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(9)}"


def entry_view(e: dict[str, Any]) -> dict[str, Any]:
    """Entry shape from Service Contracts section 1."""
    keys = ("seq", "type", "customer_id", "item", "amount_paise", "proof_status",
            "owner_clip_sha256", "customer_clip_sha256", "prev_hash", "entry_hash",
            "committed_at", "allocations", "dispute_status")
    out = {k: e.get(k) for k in keys if k in e}
    if isinstance(out.get("committed_at"), datetime):
        out["committed_at"] = out["committed_at"].astimezone(timezone.utc).isoformat()
    return out


def to_response(result: Any) -> dict[str, Any]:
    """Serialize a ledger result into the saved receipt response (JSON-safe)."""
    if isinstance(result, Ok):
        v = result.value
        if isinstance(v, Committed):
            return {"outcome": "committed", "entry": v.entry, "balance_paise": v.balance_paise, "text": v.text}
        if isinstance(v, Retry):
            return {"outcome": "mismatch" if v.reason == "mismatch" else "retry", "attempts": v.attempts,
                    "heard_amount_inr": v.heard_amount_inr, "text": v.text}
        if isinstance(v, Rejected):
            return {"outcome": "rejected", "text": v.text}
        if isinstance(v, Clarify):
            return {"kind": "clarify", "text": v.question, "candidates": v.candidates}
        if isinstance(v, dict):
            return v
    if isinstance(result, Conflict):
        return {"error": result.reason, "detail": result.detail}
    return {"error": type(result).__name__, **({} if not hasattr(result, "__dataclass_fields__") else asdict(result))}


class Ledger:
    def __init__(self, db: firestore.AsyncClient, cfg: Settings = default_settings,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.db = db
        self.cfg = cfg
        self.now = now
        self.receipts = Receipts(db, cfg.receipt_lease_s, now)

    # ---- references -------------------------------------------------------
    def shop_ref(self, shop_id: str):
        return self.db.collection("shops").document(shop_id)

    def customer_ref(self, shop_id: str, cus: str):
        return self.shop_ref(shop_id).collection("customers").document(cus)

    def proposal_ref(self, shop_id: str, prp: str):
        return self.shop_ref(shop_id).collection("proposals").document(prp)

    def entry_ref(self, shop_id: str, seq: int):
        return self.shop_ref(shop_id).collection("entries").document(f"{seq:08d}")

    def used_clip_ref(self, shop_id: str, sha: str):
        return self.shop_ref(shop_id).collection("used_clips").document(sha)

    # ---- reads ------------------------------------------------------------
    async def customers(self, shop_id: str) -> dict[str, dict]:
        out = {}
        async for snap in self.shop_ref(shop_id).collection("customers").stream():
            out[snap.id] = snap.to_dict()
        return out

    async def balance(self, shop_id: str, customer_id: str) -> Ok | NotFound | Unavailable:
        """Never returns 0 on an error (LLD section 2)."""
        try:
            snap = await self.customer_ref(shop_id, customer_id).get()
            if not snap.exists:
                return NotFound("customer")
            c = snap.to_dict()
            last = None
            if c.get("last_seq"):
                es = await self.entry_ref(shop_id, c["last_seq"]).get()
                last = entry_view(es.to_dict()) if es.exists else None
            say = speech.full_name(c)
            return Ok({"balance_paise": c.get("balance_paise", 0), "last_entry": last,
                       "say": speech.balance_text(say, c.get("balance_paise", 0))})
        except (gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.InternalServerError):
            return Unavailable("store")

    async def entries(self, shop_id: str) -> list[dict]:
        q = self.shop_ref(shop_id).collection("entries").order_by("seq")
        return [s.to_dict() async for s in q.stream()]

    # ---- proposals ----------------------------------------------------------
    @staticmethod
    def proposal_id_for(shop_id: str, op_id: str | None) -> str:
        """Same (shop, op_id) -> same proposal id, so a repeated owner turn can't make a second
        proposal (hedged model call, client retry, stale-lease takeover)."""
        if not op_id:
            return new_id("prp")
        return "prp_" + hashlib.sha256(f"{shop_id}|{op_id}".encode("utf-8")).hexdigest()[:20]

    @staticmethod
    def proposal_view(doc: dict[str, Any], duplicate: bool = False) -> dict[str, Any]:
        exp = doc["expires_at"]
        view = {"kind": "proposal", "proposal": {
            "id": doc["id"], "type": doc["type"], "customer": {"id": doc["customer_id"], "name": doc["customer_name"]},
            "item": doc["item"], "amount_paise": doc["amount_paise"],
            "expires_at": exp.isoformat() if isinstance(exp, datetime) else exp,
            "readback_text": doc["readback_text"]}, "text": doc["readback_text"]}
        if duplicate:
            view["duplicate"] = True
        return view

    async def create_proposal(self, shop_id: str, args: ProposalArgs, owner_clip_sha256: str,
                              op_id: str | None = None) -> Ok | Clarify | Invalid | Unavailable:
        """Guard the slots, supersede the open proposal, save the new one (LLD section 2).

        Idempotent on op_id: the proposal id is derived from (shop, op_id). If it already exists,
        the saved proposal comes back unchanged (with duplicate=True), whatever the new slots say."""
        prp = self.proposal_id_for(shop_id, op_id)
        prp_ref = self.proposal_ref(shop_id, prp)
        if op_id:
            existing = await prp_ref.get()
            if existing.exists:
                return Ok(self.proposal_view(existing.to_dict(), duplicate=True))
        if args.type == "CREDIT":
            args = replace(args, item=normalize_item(args.item))              # D16
        customers = await self.customers(shop_id)
        verdict = check(args, customers, max_entry_inr=self.cfg.max_entry_inr)
        if isinstance(verdict, (Clarify, Invalid)):
            if op_id and isinstance(verdict, Clarify):
                await self.receipts.finish(shop_id, op_id, to_response(Ok(verdict)))
            return verdict
        customer = verdict.value
        say = speech.full_name(customer)       # full stored name (D18)
        amount_paise = args.amount_inr * 100
        if args.type == "CREDIT":
            text = speech.credit_readback(amount_paise, args.item, say)
            state = "AWAITING_CONFIRMATION"
        else:
            text = speech.payment_readback(amount_paise, say)
            state = "AWAITING_OWNER"
        now = self.now()
        doc = {
            "id": prp, "type": args.type, "customer_id": args.customer_ref,
            "customer_name": say, "item": args.item if args.type == "CREDIT" else "",
            "amount_paise": amount_paise, "confidence": clamp_confidence(args.confidence),  # D15: logged only
            "owner_clip_sha256": owner_clip_sha256, "readback_text": text, "state": state,
            "attempts": 0, "expires_at": now + timedelta(seconds=self.cfg.proposal_ttl_s),
            "prompt_version": self.cfg.prompt_version, "created_at": now, "op_id": op_id,
        }
        view = self.proposal_view(doc)
        shop_ref = self.shop_ref(shop_id)

        @firestore.async_transactional
        async def run(tx):
            mine = await prp_ref.get(transaction=tx)          # read first: a racing twin serializes here
            shop = await shop_ref.get(transaction=tx)
            if mine.exists:
                return Ok(self.proposal_view(mine.to_dict(), duplicate=True))
            if not shop.exists:
                return NotFound("shop")
            old_id = shop.to_dict().get("open_proposal_id")
            old = await self.proposal_ref(shop_id, old_id).get(transaction=tx) if old_id else None
            if old is not None and old.exists and old.to_dict().get("state") in OPEN_STATES:
                tx.update(old.reference, {"state": "SUPERSEDED", "superseded_by": prp})
            tx.create(prp_ref, doc)
            tx.update(shop_ref, {"open_proposal_id": prp})
            if op_id:
                self.receipts.mark_done_tx(tx, shop_id, op_id, view)
            return Ok(view)

        lost = object()
        for _round in range(2):
            result = await self._run(run, on_exists=lost)
            if result is lost or (op_id and isinstance(result, Unavailable) and result.dependency == "store_contention"):
                # A twin with the same op_id raced us: return its proposal if it landed,
                # otherwise (both aborted each other) try once more.
                snap = await prp_ref.get()
                if snap.exists:
                    return Ok(self.proposal_view(snap.to_dict(), duplicate=True))
                await asyncio.sleep(random.uniform(0.05, 0.25))
                continue
            return result
        return Unavailable("store_contention")

    # ---- commits --------------------------------------------------------------
    async def commit_credit(self, shop_id: str, proposal_id: str, verdict: Verdict,
                            customer_clip_sha256: str, op_id: str | None = None):
        """Commit rule (Service Contracts section 3): affirmation == YES and the heard amount
        equals the proposal amount. Missing amount or NONE -> Retry. NO -> Rejected."""
        return await self._commit(shop_id, proposal_id, op_id, mode="credit", verdict=verdict,
                                  customer_clip_sha256=customer_clip_sha256)

    async def commit_unconfirmed(self, shop_id: str, proposal_id: str, op_id: str | None = None):
        """Owner's explicit 'Save without proof' (HLD invariant 1 exception)."""
        return await self._commit(shop_id, proposal_id, op_id, mode="unconfirmed")

    async def decide_payment(self, shop_id: str, proposal_id: str, yes: bool, op_id: str | None = None):
        return await self._commit(shop_id, proposal_id, op_id, mode="payment", yes=yes)

    async def _commit(self, shop_id: str, proposal_id: str, op_id: str | None, *, mode: str,
                      verdict: Verdict | None = None, customer_clip_sha256: str | None = None,
                      yes: bool = False):
        shop_ref = self.shop_ref(shop_id)
        prp_ref = self.proposal_ref(shop_id, proposal_id)
        now = self.now()

        @firestore.async_transactional
        async def run(tx):
            # ---- all reads first (Firestore rule) ----
            prp_snap = await prp_ref.get(transaction=tx)
            if not prp_snap.exists:
                return NotFound("proposal")
            p = prp_snap.to_dict()
            shop_snap = await shop_ref.get(transaction=tx)
            if not shop_snap.exists:
                return NotFound("shop")
            shop = shop_snap.to_dict()
            cus_ref = self.customer_ref(shop_id, p["customer_id"])
            cus_snap = await cus_ref.get(transaction=tx)
            clip_ref = self.used_clip_ref(shop_id, customer_clip_sha256) if customer_clip_sha256 else None
            clip_snap = await clip_ref.get(transaction=tx) if clip_ref else None

            def done(result):
                if op_id:
                    self.receipts.mark_done_tx(tx, shop_id, op_id, to_response(result))
                return result

            # ---- state guards (LLD section 5) ----
            expected_state = "AWAITING_OWNER" if mode == "payment" else "AWAITING_CONFIRMATION"
            state = p.get("state")
            if state == "SUPERSEDED":
                return done(Conflict("superseded"))
            if state == "EXPIRED":
                return done(Conflict("expired"))
            if state not in OPEN_STATES:
                detail = None
                if p.get("entry_seq"):
                    es = await self.entry_ref(shop_id, p["entry_seq"]).get()
                    detail = entry_view(es.to_dict()) if es.exists else None
                return done(Conflict("already_final", detail))
            if state != expected_state:
                return done(Invalid("proposal_type"))
            if shop.get("open_proposal_id") != proposal_id:
                tx.update(prp_ref, {"state": "SUPERSEDED"})
                return done(Conflict("superseded"))
            if now >= p["expires_at"]:
                tx.update(prp_ref, {"state": "EXPIRED"})
                tx.update(shop_ref, {"open_proposal_id": None})
                return done(Conflict("expired"))

            # ---- decision ----
            if mode == "credit":
                assert verdict is not None
                if verdict.affirmation == "NO":
                    tx.update(prp_ref, {"state": "REJECTED", "verdict": asdict(verdict)})
                    tx.update(shop_ref, {"open_proposal_id": None})
                    return done(Ok(Rejected(speech.REJECTED_TEXT)))
                attempts = p.get("attempts", 0) + 1
                if verdict.affirmation != "YES" or verdict.heard_amount_inr is None:
                    tx.update(prp_ref, {"attempts": attempts, "last_verdict": asdict(verdict)})
                    return done(Ok(Retry("unclear", attempts, None, speech.UNCLEAR_TEXT)))
                if verdict.heard_amount_inr * 100 != p["amount_paise"]:
                    tx.update(prp_ref, {"attempts": attempts, "last_verdict": asdict(verdict)})
                    return done(Ok(Retry("mismatch", attempts, verdict.heard_amount_inr,
                                         speech.mismatch_text(verdict.heard_amount_inr))))
                if clip_snap is not None and clip_snap.exists:
                    return done(Conflict("clip_reused"))
                proof_status, final_state = "CONFIRMED", "COMMITTED"
            elif mode == "unconfirmed":
                proof_status, final_state = "UNCONFIRMED", "COMMITTED_UNCONFIRMED"
            else:  # payment
                if not yes:
                    tx.update(prp_ref, {"state": "REJECTED"})
                    tx.update(shop_ref, {"open_proposal_id": None})
                    return done(Ok(Rejected("Theek hai, nahi likha.")))
                proof_status, final_state = "NA", "COMMITTED"

            # ---- the write (acknowledgement boundary) ----
            cus = cus_snap.to_dict() if cus_snap.exists else {}
            seq = int(shop.get("head_seq", 0)) + 1
            prev = shop.get("head_hash") or GENESIS_HASH
            open_credits = list(cus.get("open_credits", []))
            allocations = []
            amount = p["amount_paise"]
            if p["type"] == "CREDIT":
                balance = cus.get("balance_paise", 0) + amount
                open_credits.append({"seq": seq, "open_paise": amount})
            else:
                balance = cus.get("balance_paise", 0) - amount
                left = amount
                for oc in open_credits:          # oldest open credits are settled first
                    if left <= 0:
                        break
                    take = min(left, oc["open_paise"])
                    if take > 0:
                        allocations.append({"seq": oc["seq"], "paise": take})
                        oc["open_paise"] -= take
                        left -= take
                open_credits = [oc for oc in open_credits if oc["open_paise"] > 0]
            entry = {
                "shop_id": shop_id, "seq": seq, "type": p["type"], "customer_id": p["customer_id"],
                "item": p.get("item", ""), "amount_paise": amount,
                "owner_clip_sha256": p.get("owner_clip_sha256"),
                "customer_clip_sha256": customer_clip_sha256 if mode == "credit" else None,
                "proof_status": proof_status, "proposal_id": proposal_id, "prev_hash": prev,
            }
            entry["entry_hash"] = entry_hash(entry)
            entry.update({"allocations": allocations, "committed_at": now, "dispute_status": "NONE",
                          "verdict": asdict(verdict) if verdict else None,
                          "prompt_version": p.get("prompt_version")})
            tx.create(self.entry_ref(shop_id, seq), entry)
            tx.update(shop_ref, {"head_seq": seq, "head_hash": entry["entry_hash"], "open_proposal_id": None})
            tx.set(cus_ref, {"balance_paise": balance, "open_credits": open_credits, "last_seq": seq}, merge=True)
            tx.update(prp_ref, {"state": final_state, "entry_seq": seq,
                                **({"verdict": asdict(verdict)} if verdict else {})})
            if clip_ref is not None and mode == "credit":
                tx.create(clip_ref, {"entry_seq": seq, "used_at": now})
            self._outbox_tx(tx, shop_id, p, seq, entry["entry_hash"], now)
            result = Ok(Committed(entry_view(entry), balance, speech.committed_text(balance)))
            return done(result)

        return await self._run(run, on_exists=Conflict("clip_reused"))

    async def reverse_entry(self, shop_id: str, seq: int, at: datetime, actor: str = "owner", *, receipt_ref=None):
        """Owner's "Entry galat thi" on an ESCALATED receipt (flow.md C6): append a REVERSAL entry (new seq
        on the hash chain; its hashed item/proposal_id name the original), lower the balance, move the
        receipt ESCALATED -> REVERSED. Entries are never edited or deleted. Once only: a second call
        finds the receipt REVERSED -> Conflict."""
        shop_ref, orig_ref = self.shop_ref(shop_id), self.entry_ref(shop_id, seq)
        receipt_ref = receipt_ref or shop_ref.collection("receipts").document(f"{seq:08d}")

        @firestore.async_transactional
        async def run(tx):
            o = await orig_ref.get(transaction=tx)
            if not o.exists:
                return NotFound("entry")
            d = o.to_dict()
            rs = await receipt_ref.get(transaction=tx)
            state = rs.to_dict().get("state") if rs.exists else None
            if state != "ESCALATED":
                return Conflict(str(state))
            shop = (await shop_ref.get(transaction=tx)).to_dict()
            cus_ref = self.customer_ref(shop_id, d["customer_id"])
            cs = await cus_ref.get(transaction=tx)
            cus = cs.to_dict() if cs.exists else {}
            new = int(shop.get("head_seq", 0)) + 1
            amount = d["amount_paise"]
            entry = {"shop_id": shop_id, "seq": new, "type": "REVERSAL", "customer_id": d["customer_id"],
                     "item": f"#{seq} hataya", "amount_paise": amount, "owner_clip_sha256": None,
                     "customer_clip_sha256": None, "proof_status": "NA", "proposal_id": f"rev-{seq}",
                     "prev_hash": shop.get("head_hash") or GENESIS_HASH}
            entry["entry_hash"] = entry_hash(entry)
            entry.update({"reverses_seq": seq, "committed_at": at, "dispute_status": "NONE", "allocations": [],
                          "actor": actor})
            open_credits = []
            for oc in cus.get("open_credits", []):
                if oc["seq"] == seq:
                    continue
                open_credits.append(oc)
            tx.create(self.entry_ref(shop_id, new), entry)
            tx.update(shop_ref, {"head_seq": new, "head_hash": entry["entry_hash"]})
            tx.set(cus_ref, {"balance_paise": cus.get("balance_paise", 0) - amount, "open_credits": open_credits,
                             "last_seq": new}, merge=True)
            tx.update(receipt_ref, {"state": "REVERSED", "reversal_seq": new, "updated_at": at,
                                    "state_history": firestore.ArrayUnion(
                                        [{"from": "ESCALATED", "to": "REVERSED", "actor": actor, "at": at}])})
            tx.create(shop_ref.collection("events").document(f"r{seq:08d}-REVERSED"),
                      {"kind": "receipt", "seq": seq, "from": "ESCALATED", "to": "REVERSED", "actor": actor,
                       "at": at, "reversal_seq": new})
            return Ok(entry)

        return await self._run(run)

    async def commit_payment(self, shop_id: str, cus: str, amount_paise: int, source: str, proof_id: str,
                             evidence: dict, at: datetime, guards: list | None = None, extra=None):
        """PAYMENT entry without a proposal: a verified screenshot or the owner's Accept (flow.md B4/B5).
        proof_id (the screenshot hash) is hashed into the entry via proposal_id. guards = doc refs that
        must not exist yet (used UTR, used image); they are created in the same transaction, so a reuse
        race commits at most once. extra(seq) -> [(doc ref, data)] are created in the same transaction
        (the payment claim and its event row, flow.md section 9)."""
        shop_ref, cus_ref = self.shop_ref(shop_id), self.customer_ref(shop_id, cus)
        guards = guards or []

        @firestore.async_transactional
        async def run(tx):
            for g in guards:
                if (await g.get(transaction=tx)).exists:
                    return Conflict("reused")
            shop = (await shop_ref.get(transaction=tx)).to_dict()
            cs = await cus_ref.get(transaction=tx)
            c = cs.to_dict() if cs.exists else {}
            seq = int(shop.get("head_seq", 0)) + 1
            open_credits, allocations, left = list(c.get("open_credits", [])), [], amount_paise
            for oc in open_credits:
                if left <= 0:
                    break
                take = min(left, oc["open_paise"])
                if take > 0:
                    allocations.append({"seq": oc["seq"], "paise": take})
                    oc["open_paise"] -= take
                    left -= take
            entry = {"shop_id": shop_id, "seq": seq, "type": "PAYMENT", "customer_id": cus, "item": "",
                     "amount_paise": amount_paise, "owner_clip_sha256": None, "customer_clip_sha256": None,
                     "proof_status": "NA", "proposal_id": f"{source}-{proof_id[:24]}",
                     "prev_hash": shop.get("head_hash") or GENESIS_HASH}
            entry["entry_hash"] = entry_hash(entry)
            entry.update({"source": source, "evidence": evidence, "allocations": allocations, "committed_at": at,
                          "dispute_status": "NONE"})
            balance = c.get("balance_paise", 0) - amount_paise
            tx.create(self.entry_ref(shop_id, seq), entry)
            tx.update(shop_ref, {"head_seq": seq, "head_hash": entry["entry_hash"]})
            tx.set(cus_ref, {"balance_paise": balance, "open_credits": [o for o in open_credits if o["open_paise"] > 0],
                             "last_seq": seq}, merge=True)
            for g in guards:
                tx.create(g, {"seq": seq, "at": at})
            for ref, data in (extra(seq) if extra else []):
                tx.set(ref, data)
            return Ok({"entry": entry, "balance_paise": balance})

        return await self._run(run, on_exists=Conflict("reused"))

    async def undo_payment(self, shop_id: str, seq: int, at: datetime, actor: str = "owner"):
        """Owner's Undo on an automatic payment: a REVERSAL entry (its hashed item names the payment),
        balance back up, the settled credits open again. The payment entry itself is never edited."""
        shop_ref, pay_ref = self.shop_ref(shop_id), self.entry_ref(shop_id, seq)

        @firestore.async_transactional
        async def run(tx):
            ps = await pay_ref.get(transaction=tx)
            if not ps.exists:
                return NotFound("entry")
            d = ps.to_dict()
            ev_ref = shop_ref.collection("events").document(f"p{seq}-UNDONE")
            if d.get("type") != "PAYMENT" or (await ev_ref.get(transaction=tx)).exists:
                return Conflict("undone")
            shop = (await shop_ref.get(transaction=tx)).to_dict()
            cus_ref = self.customer_ref(shop_id, d["customer_id"])
            cs = await cus_ref.get(transaction=tx)
            c = cs.to_dict() if cs.exists else {}
            new = int(shop.get("head_seq", 0)) + 1
            entry = {"shop_id": shop_id, "seq": new, "type": "REVERSAL", "customer_id": d["customer_id"],
                     "item": f"#{seq} payment hataya", "amount_paise": d["amount_paise"], "owner_clip_sha256": None,
                     "customer_clip_sha256": None, "proof_status": "NA", "proposal_id": f"rev-{seq}",
                     "prev_hash": shop.get("head_hash") or GENESIS_HASH}
            entry["entry_hash"] = entry_hash(entry)
            entry.update({"reverses_seq": seq, "committed_at": at, "dispute_status": "NONE", "allocations": [],
                          "actor": actor})
            opened = {o["seq"]: dict(o) for o in c.get("open_credits", [])}
            for a in d.get("allocations", []):
                opened.setdefault(a["seq"], {"seq": a["seq"], "open_paise": 0})["open_paise"] += a["paise"]
            balance = c.get("balance_paise", 0) + d["amount_paise"]
            tx.create(self.entry_ref(shop_id, new), entry)
            tx.update(shop_ref, {"head_seq": new, "head_hash": entry["entry_hash"]})
            tx.set(cus_ref, {"balance_paise": balance, "open_credits": sorted(opened.values(), key=lambda o: o["seq"]),
                             "last_seq": new}, merge=True)
            tx.create(ev_ref, {"kind": "payment", "seq": seq, "to": "UNDONE", "actor": actor, "at": at,
                               "reversal_seq": new})
            return Ok({"entry": entry, "balance_paise": balance})

        return await self._run(run)

    def _outbox_tx(self, tx, shop_id: str, p: dict, seq: int, ehash: str, now: datetime) -> None:
        """Work after the reply that may not be lost (Service Contracts section 5).

        Ids carry the entry hash: deterministic for one commit, but unique across ledger resets.
        (With {shop}_{seq} alone, the first commit after a demo reset collided with an old row
        and failed as "clip_reused": found 5 Dec by the Cloud Run smoke test.)"""
        outbox = self.db.collection("outbox")
        tag = f"{shop_id}_{seq}_{ehash[:12]}"
        if self.cfg.receipts_enabled:
            tx.create(outbox.document(f"obx_rcpt_{tag}"), {
                "kind": "SEND_RECEIPT", "payload": {"shop_id": shop_id, "seq": seq, "entry_hash": ehash},
                "state": "PENDING", "attempts": 0, "created_at": now})
        if self.cfg.reminders_enabled and p["type"] == "CREDIT":
            due = (now.astimezone(IST) + timedelta(days=self.cfg.reminder_after_days)).date().isoformat()
            tx.create(outbox.document(f"obx_rem_{tag}"), {
                "kind": "SCHEDULE_REMINDER",
                "payload": {"shop_id": shop_id, "customer_id": p["customer_id"], "due_date": due},
                "state": "PENDING", "attempts": 0, "created_at": now})

    async def _run(self, fn, on_exists=None):
        """Run a transaction once more on contention (LLD section 3), map store outages.
        A create() that loses a race fails the whole commit; on_exists says what that means."""
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(random.uniform(0.05, 0.25))   # jitter breaks a livelock between two retries
            try:
                return await fn(self.db.transaction())
            except (gexc.AlreadyExists, gexc.Conflict):
                if on_exists is not None:
                    return on_exists
                raise
            except gexc.Aborted:
                if attempt == 1:
                    return Unavailable("store_contention")
            except ValueError as exc:
                # The async client wraps "retries exhausted" in ValueError (async_transaction.py).
                if "Failed to commit transaction" not in str(exc):
                    raise
                if attempt == 1:
                    return Unavailable("store_contention")
            except (gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.InternalServerError):
                return Unavailable("store")
        return Unavailable("store")

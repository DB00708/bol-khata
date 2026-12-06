"""Customer payment claims ("Maine pay kar diya" on WhatsApp).

A claim never changes the balance. The owner sees it in the PWA; Haan turns it into a normal
PAYMENT proposal + owner decision (hash chain, balance, outbox receipt), Nahi rejects it and tells
the customer. Op ids are derived from the claim, so a double tap commits at most once.
"""
from __future__ import annotations

from typing import Any

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from app.gateway import flows
from app.ledger import speech
from app.ledger.guard import ProposalArgs
from app.ledger.hashing import sha256_bytes
from app.ledger.store import Ledger
from app.results import Conflict, Duplicate, Ok


def claim_text(name: str, amount_paise: int) -> str:
    return f"{name} kehte hain {speech.inr(amount_paise)} UPI se de diya. Confirm karein?"


async def pending(notifier, shop_id: str) -> list[dict[str, Any]]:
    col = notifier.shop(shop_id).collection("claims")
    out = []
    async for s in col.where(filter=FieldFilter("state", "in", ["PENDING", "CONFIRMING"])).stream():
        d = s.to_dict()
        out.append({"customer_id": d["customer_id"], "name": d.get("customer_name", ""),
                    "amount_paise": d["amount_paise"], "claim_id": d.get("claim_id"),
                    "text": claim_text(d.get("customer_name", ""), d["amount_paise"])})
    return out


async def decide(ledger: Ledger, voice, notifier, shop_id: str, cus: str, yes: bool,
                 request_id: str = "") -> dict[str, Any]:
    cref = notifier.claim_ref(shop_id, cus)

    @firestore.async_transactional
    async def move(tx):
        s = await cref.get(transaction=tx)
        if not s.exists:
            return None
        d = s.to_dict()
        st = d.get("state")
        if st in ("CONFIRMED", "REJECTED"):
            return ("final", d)
        if st == "CONFIRMING" and not yes:
            return ("busy", d)                      # Haan already started: it finishes, Nahi cannot undo it
        if st == "PENDING":
            tx.update(cref, {"state": "CONFIRMING" if yes else "REJECTED"})
        return ("go", d)

    r = await move(notifier.db.transaction())
    if r is None:
        return {"status": 404, "error": "no_claim"}
    what, d = r
    if what == "final":
        return {"status": 200, "duplicate": True, "outcome": d["state"].lower(), "text": "Ho chuka hai."}
    if what == "busy":
        return {"status": 409, "error": "confirming"}
    claim_id = d.get("claim_id", "0")
    if not yes:
        await notifier.reject_claim_notice(shop_id, cus, claim_id)
        return {"status": 200, "outcome": "rejected", "text": "Theek hai, payment nahi likha."}

    base = f"claim-{cus}-{claim_id}"
    op1 = f"{base}-p"
    began = await ledger.receipts.begin(shop_id, op1, sha256_bytes(op1.encode()))
    if isinstance(began, Conflict):
        return {"status": 409, "error": "busy"}
    prp = Ledger.proposal_id_for(shop_id, op1)
    if not isinstance(began, Duplicate):
        made = await ledger.create_proposal(
            shop_id, ProposalArgs(type="PAYMENT", customer_ref=cus, amount_inr=d["amount_paise"] // 100,
                                  confidence=1.0), "", op1)
        if not isinstance(made, Ok):
            await ledger.receipts.abandon(shop_id, op1)
            await cref.update({"state": "PENDING"})
            return {"status": 400, "error": type(made).__name__.lower(), "text": speech.RETRY_TEXT}
    body = await flows.owner_decision(ledger, voice, shop_id, prp, f"{base}-d", "payment", yes=True,
                                      request_id=request_id)
    if body.get("outcome") == "committed" or (body.get("duplicate") and body.get("status") == 200):
        await cref.update({"state": "CONFIRMED", "entry_seq": (body.get("entry") or {}).get("seq")})
    return body

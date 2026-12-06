"""Policy guard: validates the slots the model proposed before anything is saved.

Hard rules (HLD section 9): shop scope from the session, never from the model;
amount 1..MAX_ENTRY_INR; customer must be exactly one known id of this shop, and (D18) the
words the owner used for the customer must fit that customer and no other (app.ledger.names).

Decision Log D15: model confidence is NOT a guard. The model reported 0.9-1.0 on every clip in
the ADK spike, noisy ones too. It is still stored on the proposal for analysis. Ambiguity is
handled by the customer list + ask_clarification, the shop-scoped id check below, and the
customer's spoken confirmation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.ledger import names, numbers, speech
from app.results import Clarify, Invalid, Ok

ProposalType = Literal["CREDIT", "PAYMENT"]


@dataclass(frozen=True)
class ProposalArgs:
    type: ProposalType
    customer_ref: str
    amount_inr: int
    confidence: float
    item: str = ""
    name_heard: str | None = None      # D18: words the owner used for the customer; None = not from the model
    amount_words: str | None = None    # D24: words the owner used for the amount; cross-checked by code


def clamp_confidence(value) -> float:
    """Logged only (D15): a bad value is clamped, never a reason to refuse."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if v != v else min(1.0, max(0.0, v))


def check(args: ProposalArgs, customers: dict[str, dict], *, max_entry_inr: int) -> Ok | Clarify | Invalid:
    """customers: {customer_id: customer_doc} for the session's shop only."""
    if args.type not in ("CREDIT", "PAYMENT"):
        return Invalid("type")
    if isinstance(args.amount_inr, bool) or not isinstance(args.amount_inr, int):
        return Invalid("amount_inr", "must be whole rupees")
    if not 1 <= args.amount_inr <= max_entry_inr:
        return Invalid("amount_inr", f"must be 1..{max_entry_inr}")
    if args.type == "CREDIT":
        item = (args.item or "").strip()
        if not item or len(item) > 60:
            return Invalid("item")
    if args.amount_words:                              # D24: Hindi number words cross-check the model's number
        parsed = numbers.parse(args.amount_words)
        if parsed is not None and parsed != args.amount_inr:
            return Clarify(speech.AMOUNT_AGAIN_TEXT, [])
        pair = numbers.confusable(args.amount_words)            # Fix C: saat/saath -> ask, never guess
        if pair is not None:
            return Clarify(speech.CONFUSABLE_TEXT[pair], [])
    if args.name_heard is not None:                    # D18: code checks the words, whatever id the model picked
        return names.resolve(args.name_heard, args.customer_ref, customers)
    customer = customers.get(args.customer_ref)
    if customer is None:
        return Clarify(speech.NAME_AGAIN_TEXT, [])
    return Ok(customer)

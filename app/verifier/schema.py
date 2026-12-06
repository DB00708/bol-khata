"""Verifier -> Ledger contract (Service Contracts section 3).

The model hears only the audio. Code compares heard_amount_inr with the proposal.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import re

from app.ledger import numbers

# D25: general Hindi/Hinglish reply words (not eval words). Used only when the model said NONE.
# A YES still commits only if the heard amount equals the proposal (ledger rule).
YES_WORDS = {"haan", "han", "ha", "haa", "ji", "jee", "hanji", "haanji", "bilkul", "ok", "okay", "theek", "thik",
             "sahi", "yes", "right", "correct"}
NO_WORDS = {"nahi", "nahin", "nai", "na", "naa", "galat", "no", "mat"}


def lexicon_affirmation(words) -> str | None:
    """YES / NO from the reply words; None when empty or when both kinds appear ("haan... nahi")."""
    if not isinstance(words, str):
        return None
    toks = set(re.findall(r"[a-z]+", words.lower()))
    yes, no = bool(toks & YES_WORDS), bool(toks & NO_WORDS)
    if yes == no:
        return None
    return "YES" if yes else "NO"

Affirmation = Literal["YES", "NO", "NONE"]

# Decision Log D10: no `transcript` on the hot path. The commit rule never used it, the clip
# + hash is the proof, and it was most of the output tokens. A transcript for logs or the
# overlay, if wanted, is made async after the commit.
RESPONSE_SCHEMA = {
    "type": "object",
    "required": ["affirmation"],
    "properties": {
        "affirmation": {"type": "string", "enum": ["YES", "NO", "NONE"]},
        "heard_amount_inr": {"type": "integer", "nullable": True},
        "heard_item": {"type": "string", "nullable": True},
        "amount_words": {"type": "string", "nullable": True},
        "reply_words": {"type": "string", "nullable": True},
    },
}


@dataclass(frozen=True)
class Verdict:
    affirmation: Affirmation
    heard_amount_inr: int | None = None
    heard_item: str | None = None

    @classmethod
    def from_json(cls, obj: dict) -> "Verdict":
        aff = obj.get("affirmation")
        if aff not in ("YES", "NO", "NONE"):
            aff = "NONE"                      # fail closed: unknown label is never YES
        if aff == "NONE":                     # D25: code fallback on general Hindi agreement/denial words
            aff = lexicon_affirmation(obj.get("reply_words")) or "NONE"
        amt = obj.get("heard_amount_inr")
        if isinstance(amt, bool) or not isinstance(amt, int):
            amt = None
        # D24: code reads the number words too. Words only -> their value; words and number
        # disagree -> no amount (the ledger then asks again, it never commits on a doubt).
        words = obj.get("amount_words")
        parsed = numbers.parse(words) if isinstance(words, str) else None
        doubt = parsed is not None and amt is not None and amt != parsed
        if parsed is not None:
            amt = None if doubt else parsed
        if amt is None and not doubt:
            # Fix B (6 Dec): no amount from the model -> read it from the customer's own words with the
            # number table. Exactly one distinct number, or nothing (two numbers = a doubt, ask again).
            found = set(numbers.numbers_in(obj.get("reply_words")))
            amt = found.pop() if len(found) == 1 else None
        item = obj.get("heard_item")
        return cls(aff, amt, item if isinstance(item, str) else None)

    @classmethod
    def unclear(cls) -> "Verdict":
        return cls("NONE")

"""Customer name check by code (Decision Log D18, approved by Divyansh 5 Dec).

The model passes `name_heard`: the words the owner used for the customer ("Sharma ji").
Code matches it against the shop's names and nicknames, whatever id the model picked:

  matches == [customer_ref]          -> Ok(customer)
  2+ matches (shared surname/nick)   -> Clarify with those ids
  1 match that is not customer_ref   -> Clarify (model and words disagree)
  0 matches / empty name_heard       -> Clarify (fail closed)

Matching: honorifics (ji, sahab, didi, aunty, ...) are dropped, spelling is folded
(aa->a, ee->i, oo->u, w->v, doubled letters), and a customer matches when every word heard
is one of the words in that customer's name, spoken name or nicknames. So "Ramesh Sharma ji"
fits only Ramesh Sharma, "Sharma ji" fits both Sharmas, "Gupta ji" fits Gupta aunty.
"""
from __future__ import annotations

import re

from app.ledger import speech
from app.results import Clarify, Ok

HONORIFICS = {"ji", "jee", "sahab", "saheb", "sahib", "saab", "didi", "di", "aunty", "auntie", "anti",
              "uncle", "bhai", "bhaiya", "bhaiyya", "bhaisahab", "madam", "sir", "mr", "mrs", "shri", "sri",
              "babu", "seth", "bhabhi", "chacha", "mausi", "amma", "dada"}
# Words around a name in Hindi speech that are not part of it.
FILLERS = {"ka", "ki", "ke", "ko", "ne", "se", "pe", "par", "mein", "wale", "wali", "wala"}


def _fold(word: str) -> str:
    w = word.lower()
    for a, b in (("aa", "a"), ("ee", "i"), ("ii", "i"), ("oo", "u"), ("uu", "u"), ("w", "v")):
        w = w.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", w)


def name_words(text: str | None) -> set[str]:
    words = re.findall(r"[a-z]+", (text or "").lower())
    return {_fold(w) for w in words if w not in HONORIFICS and w not in FILLERS}


def customer_words(c: dict) -> set[str]:
    out = name_words(c.get("name")) | name_words(c.get("say_name"))
    for n in c.get("nicknames") or []:
        out |= name_words(n)
    return out


def matching_ids(name_heard: str | None, customers: dict[str, dict]) -> list[str]:
    heard = name_words(name_heard)
    if not heard:
        return []
    return [cid for cid, c in customers.items() if heard <= customer_words(c)]


def resolve(name_heard: str | None, customer_ref: str, customers: dict[str, dict]) -> Ok | Clarify:
    ids = matching_ids(name_heard, customers)
    if ids == [customer_ref]:
        return Ok(customers[customer_ref])
    if len(ids) == 1 and customer_ref in customers:          # words and model disagree: ask with both
        ids = ids + [customer_ref]
    names = [speech.full_name(customers[c]) for c in ids]
    return Clarify(speech.which_customer_text(names), ids)

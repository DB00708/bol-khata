"""Item normalization (Decision Log D16).

The model writes items the way it hears them: "aata", "sabun aur surf", "1 kilo cheeni".
The app saves the canonical form, and the eval compares canonical forms, so spelling
variants don't count as wrong entries.

normalize_item("Sabun aur Surf") -> "sabun + surf"
items_match("aata", "atta")      -> True   (order of parts is ignored)

D23 spelling fold: after the exact alias lookup, a part is looked up by its folded spelling
(spaces and hyphens removed, aa->a, ee->i, oo->u, o/u->a, w->v, kh->k, ph->f, ay->ai, doubled
letters), so "saboon", "sarf", "chaypatti", "makkan" reach the same canonical item.
items_match compares folded forms, so an unknown item spelt two ways still matches.

The alias table holds common Hindi/Hinglish grocery transliterations and English synonyms.
It is generic shop vocabulary, not a copy of the eval labels: unknown items pass through
lower-cased with filler words removed.
"""
from __future__ import annotations

import re

# variant -> canonical (canonical forms are lower case; "parle-g" keeps its hyphen)
ALIASES: dict[str, str] = {
    "aata": "atta", "ata": "atta", "atta": "atta", "aatta": "atta", "gehun atta": "atta", "flour": "atta",
    "chini": "cheeni", "cheeni": "cheeni", "shakkar": "cheeni", "sugar": "cheeni",
    "dal": "daal", "daal": "daal", "dhal": "daal", "lentils": "daal",
    "chawal": "chawal", "chaawal": "chawal", "chaval": "chawal", "rice": "chawal",
    "basmati": "basmati chawal", "basmati chawal": "basmati chawal", "basmati rice": "basmati chawal",
    "anda": "ande", "ande": "ande", "anday": "ande", "egg": "ande", "eggs": "ande",
    "doodh": "doodh", "dudh": "doodh", "dood": "doodh", "milk": "doodh",
    "makhan": "makkhan", "makkhan": "makkhan", "makhkhan": "makkhan", "butter": "makkhan",
    "bread": "bread", "double roti": "bread", "pav": "bread",
    "maggi": "maggi", "maggie": "maggi", "noodles": "maggi",
    "parle g": "parle-g", "parleg": "parle-g", "parle": "parle-g",
    "chai patti": "chai patti", "chaipatti": "chai patti", "chai": "chai patti", "chai ki patti": "chai patti",
    "patti": "chai patti", "tea": "chai patti", "tea leaves": "chai patti",
    "sarson tel": "sarson tel", "sarson ka tel": "sarson tel", "sarso tel": "sarson tel",
    "mustard oil": "sarson tel", "kadwa tel": "sarson tel",
    "tel": "tel", "oil": "tel",
    "masala": "masale", "masale": "masale", "masaale": "masale", "spices": "masale",
    "sabun": "sabun", "saabun": "sabun", "soap": "sabun",
    "surf": "surf", "detergent": "surf", "washing powder": "surf",
    "cold drink": "cold drink", "colddrink": "cold drink", "cold drinks": "cold drink", "soft drink": "cold drink",
    "besan": "besan", "gram flour": "besan",
    "poha": "poha", "pohe": "poha", "chivda": "poha",
    "paneer": "paneer", "panir": "paneer",
    "dahi": "dahi", "dahee": "dahi", "curd": "dahi",
    "ghee": "ghee", "ghi": "ghee", "desi ghee": "ghee",
    "namkeen": "namkeen", "namkin": "namkeen",
    "ration": "ration", "raashan": "ration", "rashan": "ration",
    "parle ji": "parle-g", "parle gee": "parle-g",
}

_SEPARATORS = re.compile(r"\s*(?:\+|,|&|/|\baur\b|\band\b|\bor\b|\bevam\b)\s*")
_FILLER = {"ka", "ki", "ke", "kilo", "kg", "kilogram", "gram", "packet", "pack", "wala", "wali", "wale",
           "ek", "do", "teen", "aadha", "half", "one", "a", "the", "some", "thoda", "udhaar", "udhar",
           "mahine", "mahina", "hafte", "hafta",
           "poore", "pure", "poora", "pura", "poori", "puri"}             # "poore mahine ka ration" -> ration
_NOT_ITEM_CHARS = re.compile(r"[^\w\s-]", re.UNICODE)


def fold_key(text: str) -> str:
    """Spelling-insensitive key for an item phrase (D23)."""
    w = re.sub(r"[^a-z]", "", text.lower())
    for a, b in (("aa", "a"), ("ee", "i"), ("ii", "i"), ("oo", "u"), ("uu", "u"), ("w", "v"), ("kh", "k"),
                 ("ph", "f"), ("ay", "ai"), ("o", "u"), ("u", "a")):
        w = w.replace(a, b)
    return re.sub(r"(.)+", r"", w)


FOLDED_ALIASES: dict[str, str] = {}
for _k, _v in ALIASES.items():
    FOLDED_ALIASES.setdefault(fold_key(_k), _v)


def _part(raw: str) -> str:
    s = _NOT_ITEM_CHARS.sub(" ", raw.lower())
    s = re.sub(r"\d+", " ", s)
    words = [w for w in s.split() if w and w not in _FILLER]
    phrase = " ".join(words).strip(" -")
    if not phrase:
        return ""
    for key in (phrase, phrase.replace("-", " "), phrase.replace("-", ""), phrase.replace(" ka ", " ")):
        if key in ALIASES:
            return ALIASES[key]
    return FOLDED_ALIASES.get(fold_key(phrase), phrase)


def item_parts(item: str | None) -> list[str]:
    """Canonical parts in spoken order, without duplicates."""
    if not item:
        return []
    out: list[str] = []
    for raw in _SEPARATORS.split(item.strip().lower()):
        p = _part(raw)
        if p and p not in out:
            out.append(p)
    return out


def normalize_item(item: str | None) -> str:
    return " + ".join(item_parts(item))


def items_match(a: str | None, b: str | None) -> bool:
    return sorted(fold_key(p) for p in item_parts(a)) == sorted(fold_key(p) for p in item_parts(b))

"""Hindi / Hinglish number words -> whole rupees, by code (Decision Log D24).

The model passes the words it heard for the amount ("dhai sau", "pachpan", "350"). Code parses
them with this table and cross-checks the model's number. It is general Hindi number vocabulary
(1-99 are irregular words in Hindi, so all are listed), not a list of eval words.

parse("dhai sau") -> 250        parse("saade chaar sau") -> 450     parse("dedh hazaar") -> 1500
parse("do sau pachaas") -> 250  parse("sava sau") -> 125            parse("paune do sau") -> 175
parse("350") -> 350             parse("teen sau rupaye") -> 300     parse("kuch") -> None

None = could not parse (unknown word, two numbers in a row, not a whole rupee): the caller
then has nothing to cross-check and keeps the model's number.

Spelling is folded like names (aa->a, ee->i, oo->u, w->v, doubled letters), but the "h" of
aspirated consonants is kept, so saath (60) and saat (7) stay different.
"""
from __future__ import annotations

import re
from fractions import Fraction

_UNITS: dict[int, tuple[str, ...]] = {
    1: ("ek", "ik"), 2: ("do", "dau"), 3: ("teen", "tin"), 4: ("char", "chaar"), 5: ("paanch", "panch"),
    6: ("chhe", "che", "chah", "chhah", "chheh", "chhai"), 7: ("saat",), 8: ("aath", "ath"), 9: ("nau", "nao"),
    10: ("das", "dus"), 11: ("gyarah", "gyaarah", "gyara"), 12: ("barah", "baarah", "bara"),
    13: ("terah", "tera"), 14: ("chaudah", "chauda"), 15: ("pandrah", "pandra", "pandhrah"),
    16: ("solah", "sola"), 17: ("satrah", "satra", "sattrah"), 18: ("atharah", "athaarah", "athara"),
    19: ("unnis", "unees", "unis"), 20: ("bees", "bis"), 21: ("ikkis", "ikees", "ikkees"),
    22: ("bais", "baees", "baais"), 23: ("teis", "teees", "teyis"), 24: ("chaubis", "chaubees"),
    25: ("pachchis", "pachees", "pachis", "pachchees"), 26: ("chhabbis", "chhabbees"),
    27: ("sattais", "sattaees", "sataees"), 28: ("atthais", "athaees", "atthaees"),
    29: ("untis", "unatees", "untees"), 30: ("tees", "tis"), 31: ("iktis", "ikattees", "iktees"),
    32: ("battis", "battees"), 33: ("tetis", "taintees", "tetees"), 34: ("chautis", "chauntees", "chautees"),
    35: ("paintis", "paintees", "pentis"), 36: ("chhattis", "chhattees"), 37: ("saintis", "saintees"),
    38: ("adtis", "arhtees", "adtees"), 39: ("untalis", "untaalees", "untalees"),
    40: ("chalis", "chaalees", "chaalis", "chalees"), 41: ("iktalis", "iktaalees"), 42: ("bayalis", "bayaalees"),
    43: ("tentalis", "taintaalees"), 44: ("chavalis", "chauvalees", "chauwalis"),
    45: ("paintalis", "paintaalees"), 46: ("chhiyalis", "chhiyaalees"), 47: ("saintalis", "saintaalees"),
    48: ("adtalis", "artaalees", "adtaalees"), 49: ("unchas", "unchaas"), 50: ("pachas", "pachaas"),
    51: ("ikyavan", "ikyaavan"), 52: ("bavan", "baavan"), 53: ("tirpan", "tirepan"), 54: ("chauvan", "chauwan"),
    55: ("pachpan",), 56: ("chhappan",), 57: ("sattavan", "sattaavan"), 58: ("atthavan", "athaavan"),
    59: ("unsath", "unsaath"), 60: ("saath", "sath"), 61: ("iksath", "iksaath"), 62: ("basath", "baasath"),
    63: ("tirsath", "tiresath"), 64: ("chausath", "chaunsath"), 65: ("painsath", "pensath"),
    66: ("chhiyasath", "chhiyaasath"), 67: ("sadsath", "sarsath"), 68: ("adsath", "arsath"),
    69: ("unhattar",), 70: ("sattar", "sattarh"), 71: ("ikhattar",), 72: ("bahattar",), 73: ("tihattar",),
    74: ("chauhattar",), 75: ("pachattar", "pachhattar"), 76: ("chhihattar",), 77: ("sathattar", "satattar"),
    78: ("athattar",), 79: ("unasi", "unaasi"), 80: ("assi", "asi"), 81: ("ikyasi", "ikyaasi"),
    82: ("bayasi", "bayaasi"), 83: ("tirasi", "tiraasi"), 84: ("chaurasi", "chauraasi"),
    85: ("pachasi", "pachaasi"), 86: ("chhiyasi", "chhiyaasi"), 87: ("sattasi", "sattaasi"),
    88: ("athasi", "athaasi"), 89: ("navasi", "nawasi"), 90: ("nabbe", "nabbey", "nabe"),
    91: ("ikyanve", "ikyaanve"), 92: ("banve", "baanve"), 93: ("tiranve", "tiraanve"), 94: ("chauranve",),
    95: ("pachanve", "pachaanve"), 96: ("chhiyanve", "chhiyaanve"), 97: ("sattanve", "sattaanve"),
    98: ("atthanve", "athaanve"), 99: ("ninyanve", "ninyaanve", "nidaanve"),
}
_HUNDRED = {"sau", "so", "sao", "hundred"}
_THOUSAND = {"hazaar", "hazar", "hajar", "hajaar", "thousand"}
_MODIFIER = {"sava": Fraction(1, 4), "savaa": Fraction(1, 4), "saade": Fraction(1, 2), "sade": Fraction(1, 2),
             "saadhe": Fraction(1, 2), "sadhe": Fraction(1, 2), "paune": Fraction(-1, 4), "pone": Fraction(-1, 4)}
_FRACTION_WORDS = {"dedh": Fraction(3, 2), "dhai": Fraction(5, 2), "dhaai": Fraction(5, 2), "adhai": Fraction(5, 2)}
_IGNORE = {"rupaye", "rupay", "rupaiya", "rupee", "rupees", "rupe", "rs", "inr", "ka", "ke", "ki", "ji", "sirf",
           "only", "bas", "aur", "and", "the", "total", "kul", "udhaar", "jama",
           # reply words around a number in a customer's answer ("teen sau sahi hai")
           "sahi", "hai", "theek", "thik", "haan", "han", "bilkul", "ok", "likh", "lo", "lijiye", "diye", "hua"}


def fold(word: str) -> str:
    w = word.lower()
    for a, b in (("aa", "a"), ("ee", "i"), ("ii", "i"), ("oo", "u"), ("uu", "u"), ("w", "v")):
        w = w.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", w)


UNITS: dict[str, int] = {}
for _n, _words in _UNITS.items():
    for _w in _words:
        UNITS.setdefault(fold(_w), _n)
_HUNDRED_F = {fold(w) for w in _HUNDRED}
_THOUSAND_F = {fold(w) for w in _THOUSAND}
_MODIFIER_F = {fold(k): v for k, v in _MODIFIER.items()}
_FRACTION_F = {fold(k): v for k, v in _FRACTION_WORDS.items()}
_IGNORE_F = {fold(w) for w in _IGNORE}


# "likh do", "de do": "do" here is the verb "give", not the number 2 (general Hindi grammar).
_VERB_DO = re.compile(r"\b(likh|likhh|de|kar|rakh|daal|dal|bata|chhod|jod|kaat|kat|bhej)\s+do\b")


def numbers_in(text: str | None) -> list[int]:
    """Every number phrase in free text ("haan 75 likh do" -> [75]; "300 ka tha, 350 nahi" -> [300, 350])."""
    if not text:
        return []
    s = _VERB_DO.sub(lambda m: m.group(1), text.lower().replace(",", " "))
    out, run = [], []
    for raw in re.findall(r"\d+|[a-z]+", s):
        t = raw if raw.isdigit() else fold(raw)
        if raw.isdigit() or t in UNITS or t in _FRACTION_F or t in _HUNDRED_F or t in _THOUSAND_F or t in _MODIFIER_F:
            if raw.isdigit() and run and run[-1].isdigit():
                out.append(run)
                run = []
            run.append(raw if raw.isdigit() else t)
        elif run:
            out.append(run)
            run = []
    if run:
        out.append(run)
    vals = [parse(" ".join(r)) for r in out]
    return [v for v in vals if v is not None]


# Fix C (6 Dec): number words that differ by one sound, so a phone or a model mixes them up
# (saat 7 / saath 60, satrah 17 / sattar 70). Code asks instead of guessing.
CONFUSABLE: dict[str, tuple[int, int]] = {}
for _w, _pair in (("saat", (7, 60)), ("saath", (7, 60)), ("sath", (7, 60)), ("sat", (7, 60)),
                  ("satrah", (17, 70)), ("satra", (17, 70)), ("sattrah", (17, 70)), ("sattar", (17, 70)),
                  ("satar", (17, 70)), ("sattarh", (17, 70))):
    CONFUSABLE.setdefault(fold(_w), _pair)


def confusable(words: str | None) -> tuple[int, int] | None:
    """The confusable pair named in the amount words, or None."""
    for raw in re.findall(r"[a-z]+", (words or "").lower()):
        if fold(raw) in CONFUSABLE:
            return CONFUSABLE[fold(raw)]
    return None


def parse(words: str | None) -> int | None:
    if not words:
        return None
    tokens = re.findall(r"\d+|[a-z]+", words.lower().replace(",", ""))
    total = chunk = Fraction(0)
    small: Fraction | None = None
    mod = Fraction(0)
    seen_number = False
    for raw in tokens:
        if raw.isdigit():
            if small is not None:
                return None
            small, seen_number = Fraction(int(raw)), True
            continue
        t = fold(raw)
        if t in _IGNORE_F:
            continue
        if t in _MODIFIER_F:
            mod = _MODIFIER_F[t]
        elif t in UNITS or t in _FRACTION_F:
            if small is not None:                       # "do teen": two numbers in a row
                return None
            small, seen_number = (Fraction(UNITS[t]) if t in UNITS else _FRACTION_F[t]), True
        elif t in _HUNDRED_F:
            chunk += ((small if small is not None else Fraction(1)) + mod) * 100
            small, mod, seen_number = None, Fraction(0), True
        elif t in _THOUSAND_F:
            base = chunk + (small if small is not None else Fraction(0))
            total += ((base if base else Fraction(1)) + mod) * 1000
            chunk, small, mod, seen_number = Fraction(0), None, Fraction(0), True
        else:
            return None                                 # unknown word: nothing to cross-check
    if not seen_number or mod:
        return None
    value = total + chunk + (small or 0)
    return int(value) if value.denominator == 1 and value > 0 else None

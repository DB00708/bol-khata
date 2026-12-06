"""D24: Hindi number words parsed by code; D23: item spelling fold."""
import pytest

from app.ledger.guard import ProposalArgs, check
from app.ledger.items import items_match, normalize_item
from app.ledger.numbers import parse
from app.ledger import speech
from app.results import Clarify, Ok
from app.verifier.schema import Verdict


@pytest.mark.parametrize("words,want", [
    ("ek", 1), ("saat", 7), ("saath", 60), ("sath", 60), ("tees", 30), ("teis", 23), ("nabbe", 90),
    ("pachpan", 55), ("pachattar", 75), ("ninyanve", 99), ("sau", 100), ("ek sau", 100), ("do sau", 200),
    ("do sau pachaas", 250), ("dhai sau", 250), ("dedh sau", 150), ("sava sau", 125), ("saade chaar sau", 450),
    ("paune do sau", 175), ("ek hazaar", 1000), ("dhai hazaar", 2500), ("saade teen hazaar", 3500),
    ("teen hazaar paanch sau", 3500), ("barah sau pachaas", 1250), ("350", 350), ("teen sau rupaye", 300),
    ("Saath rupaye", 60), ("chaar sau chaalis", 440), ("das hazaar", 10000), ("teen sau sahi hai", 300),
    ("haan pachpan likh lo", 55),
])
def test_parse(words, want):
    assert parse(words) == want


@pytest.mark.parametrize("words", ["", None, "kuch", "do teen", "dedh", "saade", "haan theek hai", "sau kuch"])
def test_parse_refuses(words):
    assert parse(words) is None


CUSTOMERS = {"cus_khan": {"name": "Khan sahab", "say_name": "Khan sahab", "nicknames": ["Khan ji"]}}


def args(amount, words):
    return ProposalArgs("CREDIT", "cus_khan", amount, 0.9, "ande", "Khan sahab", words)


def test_guard_amount_cross_check():
    assert isinstance(check(args(50, "pachaas"), CUSTOMERS, max_entry_inr=10000), Ok)
    assert check(args(7, "saath"), CUSTOMERS, max_entry_inr=10000) == Clarify(speech.AMOUNT_AGAIN_TEXT, [])
    assert isinstance(check(args(60, "something odd"), CUSTOMERS, max_entry_inr=10000), Ok)   # unparsed: model's number
    assert isinstance(check(args(60, None), CUSTOMERS, max_entry_inr=10000), Ok)


def test_verdict_uses_words():
    assert Verdict.from_json({"affirmation": "YES", "heard_amount_inr": None, "amount_words": "tees"}).heard_amount_inr == 30
    assert Verdict.from_json({"affirmation": "YES", "heard_amount_inr": 30, "amount_words": "tees"}).heard_amount_inr == 30
    assert Verdict.from_json({"affirmation": "YES", "heard_amount_inr": 3, "amount_words": "tees"}).heard_amount_inr is None
    assert Verdict.from_json({"affirmation": "YES", "heard_amount_inr": 30, "amount_words": "hmm"}).heard_amount_inr == 30


@pytest.mark.parametrize("a,b", [("mahine rashan", "ration"), ("sabun + sarf", "sabun + surf"), ("saboon", "sabun"),
                                 ("parle ji + chay patti", "Parle-G + chai patti"), ("bread + makkan", "bread + makkhan"),
                                 ("basmati chaval", "basmati chawal")])
def test_item_fold_matches_spellings(a, b):
    assert items_match(a, b)


@pytest.mark.parametrize("a,b", [("poha", "besan + poha"), ("khata", "dahi"), ("kaata", "atta"), ("ghee", "dahi")])
def test_item_fold_keeps_real_misses(a, b):
    assert not items_match(a, b)


def test_normalize_uses_fold():
    assert normalize_item("Saboon aur Sarf") == "sabun + surf"


@pytest.mark.parametrize("words,want", [("bilkul", "YES"), ("ji haan", "YES"), ("theek hai", "YES"), ("sahi hai", "YES"),
                                        ("hanji", "YES"), ("nahi", "NO"), ("galat hai", "NO"), ("haan nahi", None),
                                        ("hmm", None), (None, None)])
def test_reply_lexicon(words, want):
    from app.verifier.schema import lexicon_affirmation
    assert lexicon_affirmation(words) == want


def test_verdict_lexicon_only_when_model_says_none():
    v = Verdict.from_json({"affirmation": "NONE", "heard_amount_inr": 90, "reply_words": "bilkul"})
    assert (v.affirmation, v.heard_amount_inr) == ("YES", 90)
    assert Verdict.from_json({"affirmation": "NO", "reply_words": "bilkul"}).affirmation == "NO"   # model's NO kept
    assert Verdict.from_json({"affirmation": "NONE", "reply_words": "haan nahi"}).affirmation == "NONE"


def test_confusable_amount_words_ask_instead_of_guessing():
    """Fix C: saat (7) / saath (60) and satrah (17) / sattar (70) differ by one sound: code asks."""
    for amount, words, pair in ((60, "saath", (7, 60)), (7, "saat", (7, 60)), (60, "saath rupaye", (7, 60)),
                                (70, "sattar", (17, 70)), (17, "satrah", (17, 70))):
        assert check(args(amount, words), CUSTOMERS, max_entry_inr=10000) == Clarify(speech.CONFUSABLE_TEXT[pair], [])
    assert isinstance(check(args(60, "sixty"), CUSTOMERS, max_entry_inr=10000), Ok)       # the way out: English
    assert isinstance(check(args(77, "sathattar"), CUSTOMERS, max_entry_inr=10000), Ok)   # a whole word, not a part


def test_numbers_in_free_text():
    from app.ledger.numbers import numbers_in
    assert numbers_in("Haan 75 likh do") == [75]                 # "likh do" is the verb, not 2
    assert numbers_in("haan do sau sahi hai") == [200]
    assert numbers_in("bilkul nabbe") == [90]
    assert numbers_in("haan par 300 ka tha, 350 nahi") == [300, 350]
    assert numbers_in("haan ji") == [] and numbers_in(None) == []


def test_verifier_reads_amount_from_reply_words_when_model_gives_none():
    """Fix B: no amount from the model -> the number table reads the customer's words; two numbers -> none."""
    v = lambda **k: Verdict.from_json({"affirmation": "YES", **k})  # noqa: E731
    assert v(heard_amount_inr=None, reply_words="Haan 75 likh do").heard_amount_inr == 75
    assert v(heard_amount_inr=None, reply_words="theek hai pachpan").heard_amount_inr == 55
    assert v(heard_amount_inr=None, reply_words="haan par 300 ka tha, 350 nahi").heard_amount_inr is None
    assert v(heard_amount_inr=None, reply_words="haan ji").heard_amount_inr is None
    # words and model number disagree = a doubt; the reply words never override it
    assert v(heard_amount_inr=40, amount_words="pachaas", reply_words="pachaas").heard_amount_inr is None

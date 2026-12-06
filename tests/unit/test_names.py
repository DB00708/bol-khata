"""D18: name_heard is checked by code against the shop's names and nicknames."""
from app.ledger import speech
from app.ledger.names import matching_ids, resolve
from app.results import Clarify, Ok
from scripts.seed_shop import CUSTOMERS as SEED

CUSTOMERS = {cid: {"name": n, "say_name": s, "nicknames": k} for cid, n, s, k in SEED}


def test_matching():
    assert matching_ids("Ramesh Sharma ji", CUSTOMERS) == ["cus_ramesh_sharma"]
    assert sorted(matching_ids("Sharma ji", CUSTOMERS)) == ["cus_ramesh_sharma", "cus_sunil_sharma"]
    assert matching_ids("sharmaa jee", CUSTOMERS) == ["cus_ramesh_sharma", "cus_sunil_sharma"]   # spelling folded
    assert matching_ids("Gupta ji", CUSTOMERS) == ["cus_gupta_aunty"]                          # nickname
    assert matching_ids("Pinky", CUSTOMERS) == ["cus_pinky"]
    assert matching_ids("Ramesh ji", CUSTOMERS) == ["cus_ramesh_sharma"]
    assert matching_ids("Ramesh Verma", CUSTOMERS) == []
    assert matching_ids("ji", CUSTOMERS) == [] and matching_ids("", CUSTOMERS) == []
    assert matching_ids("शर्मा जी", CUSTOMERS) == []                                           # not Latin: fail closed


def test_resolve_rules():
    assert isinstance(resolve("Ramesh Sharma ji", "cus_ramesh_sharma", CUSTOMERS), Ok)
    both = resolve("Sharma ji", "cus_ramesh_sharma", CUSTOMERS)
    assert isinstance(both, Clarify) and both.question == "Kaunse? Ramesh Sharma ji ya Sunil Sharma ji?"
    wrong = resolve("Ramesh Sharma ji", "cus_sunil_sharma", CUSTOMERS)                          # words vs model id
    assert isinstance(wrong, Clarify) and wrong.candidates == ["cus_ramesh_sharma", "cus_sunil_sharma"]
    nobody = resolve("Ramesh Verma", "cus_verma", CUSTOMERS)
    assert isinstance(nobody, Clarify) and nobody.question == speech.NAME_AGAIN_TEXT


def test_full_name_is_used_for_readback():
    for c in CUSTOMERS.values():                       # every seeded spoken name holds the full stored name
        assert set(c["name"].lower().split()) <= set(speech.full_name(c).lower().split())
    assert speech.full_name({"name": "Ramesh Sharma", "say_name": "Sharma ji"}) == "Ramesh Sharma"

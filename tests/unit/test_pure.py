"""Unit tests that need no emulator: hash chain, spoken numbers, guard, verdict parsing."""
from app.ledger.guard import ProposalArgs, check
from app.ledger.hashing import GENESIS_HASH, entry_hash, verify_chain
from app.ledger.speech import balance_text, committed_text, credit_readback, inr
from app.results import Clarify, Invalid, Ok
from app.verifier.schema import Verdict

CUSTOMERS = {"cus_ramesh_sharma": {"name": "Ramesh Sharma", "say_name": "Ramesh Sharma ji"}}


def _chain(n):
    prev, out = GENESIS_HASH, []
    for seq in range(1, n + 1):
        e = {"shop_id": "s", "seq": seq, "type": "CREDIT", "customer_id": "c", "item": "atta",
             "amount_paise": 20000, "owner_clip_sha256": "a", "customer_clip_sha256": "b",
             "proof_status": "CONFIRMED", "proposal_id": f"p{seq}", "prev_hash": prev}
        e["entry_hash"] = entry_hash(e)
        prev = e["entry_hash"]
        out.append(e)
    return out


def test_chain_verifies_and_detects_tamper():
    chain = _chain(3)
    assert verify_chain(chain) == (True, 3, None)
    chain[1]["amount_paise"] = 30000                    # edit entry 2 without rehashing
    assert verify_chain(chain) == (False, 2, 2)


def test_hash_ignores_fields_outside_the_list():
    e = _chain(1)[0]
    h = e["entry_hash"]
    e["committed_at"] = "whenever"
    assert entry_hash(e) == h


def test_inr_indian_grouping():
    assert inr(20000) == "₹200"
    assert inr(145000) == "₹1,450"
    assert inr(12345600) == "₹1,23,456"
    assert inr(-5000) == "-₹50"


def test_readback_built_from_fields():
    assert credit_readback(20000, "atta", "Sharma ji") == "₹200, atta, Sharma ji. Confirm karenge?"
    assert committed_text(145000) == "Ho gaya. Total ₹1,450 baaki."


def _args(**kw):
    base = dict(type="CREDIT", customer_ref="cus_ramesh_sharma", amount_inr=200, confidence=0.93, item="atta")
    base.update(kw)
    return ProposalArgs(**base)


def test_guard():
    ok = check(_args(), CUSTOMERS, max_entry_inr=10000)
    assert isinstance(ok, Ok)
    assert isinstance(check(_args(amount_inr=10001), CUSTOMERS, max_entry_inr=10000), Invalid)
    assert isinstance(check(_args(amount_inr=0), CUSTOMERS, max_entry_inr=10000), Invalid)
    assert isinstance(check(_args(amount_inr=True), CUSTOMERS, max_entry_inr=10000), Invalid)
    assert isinstance(check(_args(customer_ref="cus_nobody"), CUSTOMERS, max_entry_inr=10000), Clarify)
    # D15: low or broken confidence is not a guard any more
    assert isinstance(check(_args(confidence=0.1), CUSTOMERS, max_entry_inr=10000), Ok)
    assert isinstance(check(_args(confidence=7), CUSTOMERS, max_entry_inr=10000), Ok)
    assert isinstance(check(_args(item=""), CUSTOMERS, max_entry_inr=10000), Invalid)


def test_verdict_fails_closed():
    assert Verdict.from_json({"affirmation": "MAYBE"}).affirmation == "NONE"
    assert Verdict.from_json({"affirmation": "YES", "heard_amount_inr": "200"}).heard_amount_inr is None
    assert Verdict.from_json({"affirmation": "YES", "heard_amount_inr": 200}).heard_amount_inr == 200


def test_negative_balance_reads_as_advance():          # Decision Log D7
    assert committed_text(-5000) == "Ho gaya. Advance ₹50 hai."
    assert balance_text("Raju", -5000) == "Raju ka advance ₹50 hai."
    assert balance_text("Raju", 145000) == "Raju ka ₹1,450 baaki hai."


def test_owner_prompt_asks_when_name_not_in_list():
    """Fix D (prompt v4): an unclear name or a name not on the list -> ask_clarification."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "prompts" / "owner.md").read_text(encoding="utf-8")
    assert "If the name is not clearly in the customer list" in text and "only sounds similar" in text


def test_pwa_khata_shows_receipt_states_and_cards():
    """flow.md section 8: each khata line shows its receipt state; owner cards for disputes and payments."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / "pwa" / "app.js").read_text(encoding="utf-8")
    for label in ('"pending"', '"confirmed"', '"vivaad mein"', '"resolved"', '"hata di gayi"'):
        assert label in js
    for card in ("Aapatti", "Payment verified", "Payment check", '"Undo"', '"Accept"', '"Reject"', "Entry galat thi"):
        assert card in js
    assert "payable_paise" in js and "/v1/claims" not in js

"""Ledger fault matrix against the Firestore emulator (LLD section 9).

Each test names the invariant (HLD section 3.2) or Design Review finding it covers.
"""
from __future__ import annotations

import asyncio
import uuid

from app.config import Settings
from app.ledger.guard import ProposalArgs
from app.ledger.hashing import GENESIS_HASH, verify_chain
from app.ledger.store import Ledger
from app.results import Committed, Conflict, Duplicate, Ok, Rejected, Retry
from app.verifier.schema import Verdict

CFG = Settings()
RAMESH = "cus_ramesh_sharma"


def ledger(db, clock):
    return Ledger(db, CFG, now=clock)


def op():
    return str(uuid.uuid4())


async def propose(lg, shop, amount=200, item="atta", customer=RAMESH, type_="CREDIT"):
    r = await lg.create_proposal(shop, ProposalArgs(type_, customer, amount, 0.93, item), "ownerclip" + uuid.uuid4().hex)
    assert isinstance(r, Ok), r
    return r.value["proposal"]["id"]


def yes(amount):
    return Verdict("YES", amount, "atta")


async def test_happy_credit_commit(db, shop, clock):
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    r = await lg.commit_credit(shop, pid, yes(200), "clip_a")
    assert isinstance(r, Ok) and isinstance(r.value, Committed)
    e = r.value.entry
    assert e["seq"] == 1 and e["prev_hash"] == GENESIS_HASH and e["proof_status"] == "CONFIRMED"
    assert r.value.balance_paise == 20000
    assert r.value.text == "Ho gaya. Total ₹200 baaki."
    shop_doc = (await lg.shop_ref(shop).get()).to_dict()
    assert shop_doc["head_seq"] == 1 and shop_doc["open_proposal_id"] is None
    assert (await lg.used_clip_ref(shop, "clip_a").get()).exists
    kinds = {s.to_dict()["kind"] async for s in db.collection("outbox").where("payload.shop_id", "==", shop).stream()}
    assert kinds == {"SEND_RECEIPT", "SCHEDULE_REMINDER"}


async def test_no_rejects_and_writes_nothing(db, shop, clock):      # invariant 6
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    r = await lg.commit_credit(shop, pid, Verdict("NO", None), "clip_b")
    assert isinstance(r.value, Rejected)
    assert (await lg.entries(shop)) == []
    assert (await lg.proposal_ref(shop, pid).get()).to_dict()["state"] == "REJECTED"


async def test_none_and_missing_amount_retry(db, shop, clock):      # invariant 6, finding 1
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    r1 = await lg.commit_credit(shop, pid, Verdict("NONE", 200), "clip_c")
    r2 = await lg.commit_credit(shop, pid, Verdict("YES", None), "clip_d")
    assert isinstance(r1.value, Retry) and r1.value.reason == "unclear"
    assert isinstance(r2.value, Retry) and r2.value.attempts == 2
    assert (await lg.entries(shop)) == []
    assert (await lg.proposal_ref(shop, pid).get()).to_dict()["state"] == "AWAITING_CONFIRMATION"


async def test_amount_mismatch_never_commits(db, shop, clock):
    lg = ledger(db, clock)
    pid = await propose(lg, shop, amount=200)
    r = await lg.commit_credit(shop, pid, yes(150), "clip_e")
    assert isinstance(r.value, Retry) and r.value.reason == "mismatch" and r.value.heard_amount_inr == 150
    assert r.value.text == "Customer ne ₹150 bola. Phir se?"
    assert (await lg.entries(shop)) == []


async def test_expired_after_120s(db, shop, clock):
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    clock.advance(121)
    r = await lg.commit_credit(shop, pid, yes(200), "clip_f")
    assert r == Conflict("expired")
    assert (await lg.entries(shop)) == []


async def test_superseded_proposal_cannot_commit(db, shop, clock):  # finding 2
    lg = ledger(db, clock)
    p1 = await propose(lg, shop, amount=200)
    p2 = await propose(lg, shop, amount=250)
    assert await lg.commit_credit(shop, p1, yes(200), "clip_g") == Conflict("superseded")
    r = await lg.commit_credit(shop, p2, yes(250), "clip_h")
    assert isinstance(r.value, Committed) and r.value.entry["amount_paise"] == 25000


async def test_clip_replay_refused(db, shop, clock):                # finding 3, invariant 5
    lg = ledger(db, clock)
    p1 = await propose(lg, shop)
    assert isinstance((await lg.commit_credit(shop, p1, yes(200), "same_clip")).value, Committed)
    p2 = await propose(lg, shop)
    assert await lg.commit_credit(shop, p2, yes(200), "same_clip") == Conflict("clip_reused")
    assert len(await lg.entries(shop)) == 1


async def test_second_confirm_is_already_final(db, shop, clock):    # invariant 5
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    await lg.commit_credit(shop, pid, yes(200), "clip_i")
    r = await lg.commit_credit(shop, pid, yes(200), "clip_j")
    assert isinstance(r, Conflict) and r.reason == "already_final" and r.detail["seq"] == 1


async def test_concurrent_confirms_commit_once(db, shop, clock):    # invariants 3 and 5
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    a, b = await asyncio.gather(lg.commit_credit(shop, pid, yes(200), "clip_k"),
                                lg.commit_credit(shop, pid, yes(200), "clip_l"))
    committed = [r for r in (a, b) if isinstance(r, Ok) and isinstance(r.value, Committed)]
    # Invariant 5: never two commits. Every non-winner is already_final or a contention give-up
    # (the client then retries with the same op_id and gets the saved result).
    assert len(committed) <= 1, (a, b)
    for r in (a, b):
        if r not in committed:
            assert (isinstance(r, Conflict) and r.reason == "already_final") or                 getattr(r, "dependency", "") == "store_contention", r
    print("RESULTS:", [type(r.value).__name__ if isinstance(r, Ok) else getattr(r, "reason", getattr(r, "dependency", "")) for r in (a, b)])
    assert len(await lg.entries(shop)) == len(committed)


async def test_save_without_proof(db, shop, clock):
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    r = await lg.commit_unconfirmed(shop, pid)
    assert r.value.entry["proof_status"] == "UNCONFIRMED" and r.value.entry["customer_clip_sha256"] is None


async def test_payment_settles_oldest_first_and_chain_holds(db, shop, clock):
    lg = ledger(db, clock)
    for amt, clip in ((200, "c1"), (300, "c2")):
        pid = await propose(lg, shop, amount=amt)
        assert isinstance((await lg.commit_credit(shop, pid, yes(amt), clip)).value, Committed)
    pay = await propose(lg, shop, amount=250, item="", type_="PAYMENT")
    r = await lg.decide_payment(shop, pay, True)
    assert r.value.entry["allocations"] == [{"seq": 1, "paise": 20000}, {"seq": 2, "paise": 5000}]
    assert r.value.balance_paise == 25000
    ok, n, bad = verify_chain(await lg.entries(shop))
    assert (ok, n, bad) == (True, 3, None)


async def test_payment_no_is_rejected(db, shop, clock):
    lg = ledger(db, clock)
    pay = await propose(lg, shop, amount=100, item="", type_="PAYMENT")
    r = await lg.decide_payment(shop, pay, False)
    assert isinstance(r.value, Rejected)
    assert (await lg.entries(shop)) == []


async def test_receipts_duplicate_and_reuse(db, shop, clock):       # idempotency
    lg = ledger(db, clock)
    o = op()
    assert isinstance(await lg.receipts.begin(shop, o, "fp1"), Ok)
    assert await lg.receipts.begin(shop, o, "fp1") == Conflict("in_progress")
    assert await lg.receipts.begin(shop, o, "fp2") == Conflict("op_id_reused")
    pid = await propose(lg, shop)
    first = await lg.commit_credit(shop, pid, yes(200), "clip_m", op_id=o)
    again = await lg.receipts.begin(shop, o, "fp1")
    assert isinstance(again, Duplicate) and again.saved["entry"]["seq"] == first.value.entry["seq"]


async def test_stale_lease_is_taken_over(db, shop, clock):
    lg = ledger(db, clock)
    o = op()
    await lg.receipts.begin(shop, o, "fp")
    clock.advance(11)
    assert isinstance(await lg.receipts.begin(shop, o, "fp"), Ok)


async def test_commit_after_demo_reset_is_not_clip_reused(db, shop, clock):
    """Found 5 Dec on Cloud Run: after `seed_shop --reset`, seq starts at 1 again and the old
    outbox row obx_rcpt_{shop}_1 made the first new commit fail as 'clip_reused'."""
    from scripts.seed_shop import seed
    lg = ledger(db, clock)
    pid = await propose(lg, shop)
    assert isinstance((await lg.commit_credit(shop, pid, yes(200), "clip_a")).value, Committed)
    await seed(db, shop, reset=True)                       # demo reset: entries, proposals, used_clips gone
    pid = await propose(lg, shop)
    r = await lg.commit_credit(shop, pid, yes(200), "clip_a")
    assert isinstance(r, Ok) and isinstance(r.value, Committed), r
    assert r.value.entry["seq"] == 1

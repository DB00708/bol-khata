"""Owner turn (agent + POST /v1/turns flow) against the emulator, with a scripted fake model.

Covers Divyansh's rule of 5 Dec: hedging the owner turn never creates two proposals.
- the hedge duplicates only the model call; the tool executes once on the winner
- propose_* is idempotent on op_id (same op_id -> same proposal)
- two concurrent owner turns with the same op_id -> exactly one proposal
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace

from app.agent.owner import OwnerAgent
from app.clipstore.store import ClipStore, MemoryBackend
from app.config import Settings
from app.gateway.flows import TurnDeps, owner_turn
from app.ledger import speech
from app.ledger.guard import ProposalArgs
from app.ledger.store import Ledger
from app.llm import fake
from app.llm.client import GeminiClient, ListSink
from app.voice.voice import Voice

CFG = Settings()
AUDIO = b"OggS" + b"\x02" * 300


def credit(amount=200, item="aata", cus="cus_ramesh_sharma", heard="Ramesh Sharma ji", conf=0.95):
    return fake.ok_tool("propose_credit", {"customer_ref": cus, "name_heard": heard, "item": item,
                                           "amount_inr": amount, "amount_words": str(amount), "confidence": conf})


def make(db, clock, *script, cfg=CFG):
    transport = fake.FakeTransport(*script)
    sink = ListSink()
    client = GeminiClient(transport, sink)
    voice = Voice(GeminiClient(fake.FakeTransport(*[fake.ok_audio()] * 10), ListSink()), cfg)
    d = TurnDeps(Ledger(db, cfg, now=clock), ClipStore(MemoryBackend()), OwnerAgent(client, cfg), voice)
    return d, transport, sink, client


async def warm(d):
    """Startup warm-up, as main.py does it (no model call)."""
    ms = await d.owner.warm_up()
    return ms


async def proposals(db, shop):
    return [s.to_dict() async for s in db.collection("shops").document(shop).collection("proposals").stream()]


async def test_credit_turn_makes_one_proposal_with_normalized_item(db, shop, clock):
    d, transport, sink, _ = make(db, clock, credit(item="Aata"))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["status"] == 200 and body["kind"] == "proposal", body
    assert body["proposal"]["item"] == "atta"                                 # D16
    assert body["text"] == "₹200, atta, Ramesh Sharma ji. Confirm karenge?"
    assert (body["tool"], body["model_steps"], len(transport.calls)) == ("propose_credit", 1, 1)
    [p] = await proposals(db, shop)
    assert p["confidence"] == 0.95 and p["owner_clip_sha256"]                # D15: logged, not a guard


async def test_hedge_runs_the_tool_once(db, shop, clock):
    """First call is slow -> one hedged duplicate. Both answer, with different amounts.
    Only the winner's tool call runs. The loser finishes later and changes nothing."""
    cfg = replace(CFG, hedge_after_s=0.1)
    d, transport, sink, client = make(db, clock, fake.slow(600, credit(amount=200)), credit(amount=300), cfg=cfg)
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    await client.drain()                                                      # let the loser finish
    assert body["proposal"]["amount_paise"] == 30000, body                    # the fast duplicate won
    assert len(transport.calls) == 2 and sorted(r["hedge"] for r in sink.rows) == [False, True]
    assert len(await proposals(db, shop)) == 1


async def test_same_op_id_returns_same_proposal(db, shop, clock):
    op = str(uuid.uuid4())
    d, *_ = make(db, clock, credit(amount=200), credit(amount=999))
    first = await owner_turn(d, shop, op, AUDIO, "audio/ogg")
    # A retry that gets past the receipt (lost receipt / stale lease): the model hears 999 this time.
    await d.ledger.receipts.abandon(shop, op)
    second = await owner_turn(d, shop, op, AUDIO, "audio/ogg")
    assert second["proposal"]["id"] == first["proposal"]["id"]
    assert second["proposal"]["amount_paise"] == 20000 and second["duplicate"] is True
    assert len(await proposals(db, shop)) == 1


async def test_two_concurrent_owner_turns_same_op_id(db, shop, clock):
    op = str(uuid.uuid4())
    d, *_ = make(db, clock, fake.slow(200, credit(amount=200)), fake.slow(200, credit(amount=250)))
    a, b = await asyncio.gather(owner_turn(d, shop, op, AUDIO, "audio/ogg"),
                                owner_turn(d, shop, op, AUDIO, "audio/ogg"))
    assert len(await proposals(db, shop)) == 1, (a, b)
    ok = [x for x in (a, b) if x["status"] == 200]
    assert ok and all(x["proposal"]["id"] == ok[0]["proposal"]["id"] for x in ok)
    assert all(x["status"] == 200 or x["error"] == "in_progress" for x in (a, b))


async def test_concurrent_create_proposal_same_op_id_past_the_receipt(db, shop, clock):
    """Ledger level: even if two writers both get past the receipt, one proposal is saved."""
    lg = Ledger(db, CFG, now=clock)
    op = str(uuid.uuid4())
    await lg.receipts.begin(shop, op, "fp")
    r1, r2 = await asyncio.gather(
        lg.create_proposal(shop, ProposalArgs("CREDIT", "cus_verma", 200, 0.9, "atta"), "c1", op),
        lg.create_proposal(shop, ProposalArgs("CREDIT", "cus_verma", 450, 0.9, "ghee"), "c1", op))
    assert r1.value["proposal"]["id"] == r2.value["proposal"]["id"]
    assert [r1.value.get("duplicate", False), r2.value.get("duplicate", False)].count(True) == 1
    assert len(await proposals(db, shop)) == 1


async def test_different_op_ids_supersede(db, shop, clock):
    d, *_ = make(db, clock, credit(amount=200), credit(amount=300))
    a = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    b = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    states = {p["id"]: p["state"] for p in await proposals(db, shop)}
    assert states == {a["proposal"]["id"]: "SUPERSEDED", b["proposal"]["id"]: "AWAITING_CONFIRMATION"}


async def test_two_tool_calls_are_refused(db, shop, clock):
    d, *_ = make(db, clock, fake.two_tool_calls())
    op = str(uuid.uuid4())
    body = await owner_turn(d, shop, op, AUDIO, "audio/ogg")
    assert (body["status"], body["llm_result"], body["text"]) == (503, "SchemaInvalid", speech.RETRY_TEXT)
    assert await proposals(db, shop) == []
    assert type(await d.ledger.receipts.begin(shop, op, "x")).__name__ == "Ok"     # op_id freed for a retry


async def test_out_of_scope_calls_no_tool(db, shop, clock):
    d, *_ = make(db, clock, fake.ok_text("Dukaan subah 8 baje khulegi."))
    op = str(uuid.uuid4())
    body = await owner_turn(d, shop, op, AUDIO, "audio/ogg")
    assert (body["kind"], body["text"], body["tool"]) == ("answer", speech.OUT_OF_SCOPE_TEXT, None)
    again = await owner_turn(d, shop, op, AUDIO, "audio/ogg")                   # receipt saved the answer
    assert again["duplicate"] is True and again["text"] == speech.OUT_OF_SCOPE_TEXT


async def test_clarify_question_is_built_by_code(db, shop, clock):
    d, *_ = make(db, clock, fake.ok_tool("ask_clarification", {
        "question": "Kaun? (model text)", "candidates": ["cus_ramesh_sharma", "cus_sunil_sharma", "cus_other_shop"]}))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify"
    assert body["text"] == "Kaunse? Ramesh Sharma ji ya Sunil Sharma ji?"
    assert body["candidates"] == ["cus_ramesh_sharma", "cus_sunil_sharma"]


async def test_unknown_customer_id_is_clarified_not_saved(db, shop, clock):
    d, *_ = make(db, clock, credit(cus="cus_nobody", heard="Nobody ji"))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify", body
    assert await proposals(db, shop) == []


async def test_balance_answer_uses_code_sentence(db, shop, clock):
    d, *_ = make(db, clock, fake.ok_tool("get_balance", {"customer_ref": "cus_pinky", "name_heard": "Pinky didi"}))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert (body["kind"], body["text"]) == ("answer", "Pinky didi ka ₹0 baaki hai.")


# ---------------------------------------------------------------- D18: name check by code
async def test_shared_surname_alone_is_clarified(db, shop, clock):
    """'Sharma ji' alone: the model picked Ramesh, code still asks which Sharma."""
    d, *_ = make(db, clock, credit(cus="cus_ramesh_sharma", heard="Sharma ji"))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify", body
    assert body["text"] == "Kaunse? Ramesh Sharma ji ya Sunil Sharma ji?"
    assert sorted(body["candidates"]) == ["cus_ramesh_sharma", "cus_sunil_sharma"]
    assert await proposals(db, shop) == []


async def test_full_name_picks_one_customer_and_readback_says_it(db, shop, clock):
    d, *_ = make(db, clock, credit(cus="cus_ramesh_sharma", heard="Ramesh Sharma ji"))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "proposal"
    assert body["proposal"]["customer"] == {"id": "cus_ramesh_sharma", "name": "Ramesh Sharma ji"}
    assert "Ramesh Sharma ji" in body["text"]                                  # full name, not "Sharma ji"


async def test_nickname_match(db, shop, clock):
    d, *_ = make(db, clock, credit(cus="cus_gupta_aunty", heard="Gupta ji", item="paneer", amount=90))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "proposal", body
    assert body["text"] == "₹90, paneer, Gupta aunty. Confirm karenge?"


async def test_model_id_disagrees_with_words_is_clarified(db, shop, clock):
    """The model picks Sunil but the owner said Ramesh: ask, never save."""
    d, *_ = make(db, clock, credit(cus="cus_sunil_sharma", heard="Ramesh Sharma ji"))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify", body
    assert body["candidates"] == ["cus_ramesh_sharma", "cus_sunil_sharma"]
    assert await proposals(db, shop) == []


async def test_balance_with_shared_surname_is_clarified(db, shop, clock):
    d, *_ = make(db, clock, fake.ok_tool("get_balance", {"customer_ref": "cus_sunil_sharma", "name_heard": "Sharma ji"}))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify" and len(body["candidates"]) == 2


async def test_missing_name_heard_is_clarified(db, shop, clock):
    d, *_ = make(db, clock, credit(heard=""))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert (body["kind"], body["text"]) == ("clarify", speech.NAME_AGAIN_TEXT)


async def test_hedge_fires_at_default_time_when_model_hangs(db, shop, clock):
    """The 5 Dec live miss: a turn failed at ~3.5 s. With the default HEDGE_AFTER_S = 1.4 and the
    4 s deadline, a hanging model must give: primary sent at 0, hedge sent at ~1.4 s, both cut
    at the attempt budget (deadline - 0.5 s reply margin), 2 usage rows, a 'Phir se boliye'
    answer, and no proposal."""
    assert CFG.hedge_after_s == 1.4 and CFG.deadline_propose_ms == 4000
    d, transport, sink, client = make(db, clock, fake.timeout_after_send(), fake.timeout_after_send())
    await warm(d)
    assert transport.calls == []                                          # warm-up made no model call
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    await client.drain()
    assert (body["status"], body["llm_result"], body["text"]) == (503, "Timeout", speech.RETRY_TEXT), body
    rows = sorted([r for r in sink.rows if r["op"] == "owner_turn"], key=lambda r: r["sent_after_ms"])
    assert [r["hedge"] for r in rows] == [False, True]
    primary, hedge = rows
    # Windows were tight enough to flake under full-suite load (5 Dec); widened, still prove the property.
    assert primary["sent_after_ms"] < 150
    assert 1350 <= hedge["sent_after_ms"] <= 1750, hedge                 # at ~1.4 s, not at 0 or the deadline
    assert primary["outcome"] == hedge["outcome"] == "unknown"           # counted as billed
    assert primary["cost_usd"] > 0 and hedge["cost_usd"] > 0              # estimated, never 0 (HLD 5.1)
    # both are cut at the same moment: the attempt budget (deadline - 0.5 s)
    assert abs((hedge["sent_after_ms"] + hedge["latency_ms"]) - primary["latency_ms"]) < 250
    assert 3300 <= body["timings_ms"]["agent"] <= 4200
    assert body["timings_ms"]["model_sent_at"] < 400, body["timings_ms"]   # warm agent (cold was ~650 ms)
    assert await proposals(db, shop) == []



async def test_d19_hedge_uses_minimal_thinking(db, shop, clock):
    """D19: the hedge is a diverse duplicate: same model, MINIMAL thinking (the primary is LOW).
    Only the winner's tool runs, and both usage rows are kept."""
    cfg = replace(CFG, hedge_after_s=0.1)
    assert (cfg.hedge_model, cfg.hedge_thinking) == ("", "MINIMAL")
    d, transport, sink, client = make(db, clock, fake.slow(600, credit(amount=200)), credit(amount=300), cfg=cfg)
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    await client.drain()
    (m1, _, c1), (m2, _, c2) = transport.calls
    assert m1 == m2 == cfg.model_owner
    lvl = lambda c: getattr(c.thinking_config.thinking_level, "value", c.thinking_config.thinking_level)
    assert (lvl(c1), lvl(c2)) == ("LOW", "MINIMAL")
    assert c1.tools and c2.tools and c1.system_instruction == c2.system_instruction   # same prompt and tools
    assert body["proposal"]["amount_paise"] == 30000 and len(await proposals(db, shop)) == 1


class StubNotifier:
    def __init__(self, result):
        self.result, self.calls = result, []

    async def send_proof(self, shop_id, cus, seq=0):
        self.calls.append((shop_id, cus, seq))
        return self.result


async def test_send_proof_tool_uses_notifier_and_speaks_the_refusal(db, shop, clock):
    from app.notifier.whatsapp import Sent
    from app.results import Ok, Refused
    for result, say in ((Refused("no_window"), speech.PROOF_NO_WINDOW_TEXT), (Ok(Sent("wamid.x")), speech.PROOF_SENT_TEXT)):
        d, *_ = make(db, clock, fake.ok_tool("send_proof", {"customer_ref": "cus_ramesh_sharma",
                                                              "name_heard": "Ramesh Sharma ji", "entry_seq": 0}))
        d = replace(d, notifier=StubNotifier(result))
        body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
        assert body["status"] == 200 and body["tool"] == "send_proof" and body["text"] == say, body
        assert d.notifier.calls == [(shop, "cus_ramesh_sharma", 0)]
    # An id that is not in this shop never reaches the notifier.
    d, *_ = make(db, clock, fake.ok_tool("send_proof", {"customer_ref": "cus_nobody", "name_heard": "Nobody ji",
                                                          "entry_seq": 0}))
    d = replace(d, notifier=StubNotifier(Ok(Sent("w"))))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify" and d.notifier.calls == []
    # D18 on send_proof: "Sharma ji ka proof bhejo" fits two customers -> clarify, nothing is sent.
    d, *_ = make(db, clock, fake.ok_tool("send_proof", {"customer_ref": "cus_ramesh_sharma", "name_heard": "Sharma ji",
                                                          "entry_seq": 0}))
    d = replace(d, notifier=StubNotifier(Ok(Sent("w"))))
    body = await owner_turn(d, shop, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["kind"] == "clarify" and set(body["candidates"]) == {"cus_ramesh_sharma", "cus_sunil_sharma"}
    assert d.notifier.calls == []

"""D11 (hedged calls, shared client, warm-up), D12 (voice fallback), Verifier contract."""
from __future__ import annotations

import asyncio
import csv
import inspect
import re
import time
from pathlib import Path

from google.genai import types

from app.config import Settings
from app.llm import fake, runtime
from app.llm.client import GeminiClient, ListSink, LlmOk, LlmRequest, Unavailable
from app.verifier.verifier import PROMPT, Verifier, build_request
from app.voice.voice import Voice

CFG = Settings()


def mk(*script):
    t = fake.FakeTransport(*script)
    sink = ListSink()
    return GeminiClient(t, sink), t, sink


def req():
    return LlmRequest(op="verifier", model="gemini-3.5-flash-lite", expect_json=True,
                      contents=[types.Content(role="user", parts=[types.Part(text="x")])],
                      config=types.GenerateContentConfig())


# ---------------------------------------------------------------- D11
async def test_hedge_takes_first_good_answer_and_records_both_rows():
    c, t, sink = mk(fake.slow(600, fake.ok_json({"affirmation": "NO"})), fake.ok_json({"affirmation": "YES"}))
    t0 = time.monotonic()
    r = await c.call(req(), time.monotonic() + 3, hedge_after_s=0.2)
    assert isinstance(r, LlmOk) and r.parsed["affirmation"] == "YES"     # the hedge answered first
    assert time.monotonic() - t0 < 0.5
    await c.drain()
    assert len(sink.rows) == 2 and sorted(row["hedge"] for row in sink.rows) == [False, True]


async def test_no_hedge_when_first_answers_in_time():
    c, t, sink = mk(fake.ok_json({"affirmation": "YES"}))
    r = await c.call(req(), time.monotonic() + 3, hedge_after_s=0.5)
    assert isinstance(r, LlmOk) and len(t.calls) == 1


async def test_max_one_hedge_no_extra_same_model_retry():
    c, t, sink = mk(fake.slow(300, fake.server_error()), fake.server_error())
    r = await c.call(req(), time.monotonic() + 3, hedge_after_s=0.1)
    await c.drain()
    assert isinstance(r, Unavailable) and len(t.calls) == 2


async def test_owner_turn_hedge_then_fallback_on_fast_fail():
    c, t, sink = mk(fake.slow(300, fake.rate_limited()), fake.rate_limited(), fake.ok_json({"ok": 1}))
    rq = req()
    rq.fallback_model = "gemini-3.8-flash"
    r = await c.call(rq, time.monotonic() + 4, hedge_after_s=0.1)
    assert isinstance(r, LlmOk) and r.model == "gemini-3.8-flash" and len(t.calls) == 3


async def test_warm_up_and_shared_client():
    c, t, sink = mk(fake.ok_text("ok"))
    runtime.set_client(c)
    try:
        assert runtime.get_client() is runtime.get_client() is c
        assert await runtime.warm_up(c) is True
        assert sink.rows[0]["op"] == "warmup" and len(t.calls) == 1
    finally:
        runtime.set_client(None)


# ---------------------------------------------------------------- D12
async def test_voice_ok_in_time():
    c, _, _ = mk(fake.ok_audio())
    v = Voice(c, CFG)
    r = await v.speak("Ho gaya. Total ₹1,450 baaki.", time.monotonic() + 3)
    assert r.tts == "gemini" and r.audio_id and r.text == "Ho gaya. Total ₹1,450 baaki."


async def test_voice_slow_goes_to_browser_and_fills_cache_later():
    c, _, _ = mk(fake.slow(1200, fake.ok_audio()))
    v = Voice(c, CFG)
    r = await v.speak("Phir se boliye.", time.monotonic() + 3)
    assert (r.tts, r.reason, r.audio_id) == ("browser", "slow", None) and r.ms < 1000
    await asyncio.sleep(0.6)
    again = await v.speak("Phir se boliye.", time.monotonic() + 3)
    assert again.reason == "cache" and again.audio_id


async def test_voice_refused_goes_to_browser_and_is_counted():
    c, _, sink = mk(fake.refused())
    v = Voice(c, CFG)
    r = await v.speak("Pinky didi ne teen sau jama kiye.", time.monotonic() + 3)
    assert (r.tts, r.reason) == ("browser", "refused")
    assert [(row["op"], row["outcome"]) for row in sink.rows] == [("tts", "refused")]


async def test_voice_down_goes_to_browser():
    c, _, _ = mk(fake.server_error(), fake.server_error())
    v = Voice(c, CFG)
    r = await v.speak("Abhi save nahi hua.", time.monotonic() + 3)
    assert (r.tts, r.reason) == ("browser", "down")


# ---------------------------------------------------------------- Verifier
def test_verifier_never_receives_the_proposal():                 # Design Review finding 1
    params = set(inspect.signature(Verifier.verify).parameters)
    assert not params & {"amount", "amount_inr", "amount_paise", "item", "proposal", "proposal_id"}
    a = build_request(b"OggS1", "audio/ogg", CFG)
    b = build_request(b"OggS1", "audio/ogg", CFG)
    assert a.contents == b.contents and a.config.system_instruction == b.config.system_instruction


def test_verifier_prompt_does_not_leak_eval_amounts_or_items():
    rows = list(csv.DictReader((Path(__file__).resolve().parents[2] / "eval" / "script_lines.csv").open(encoding="utf-8")))
    p = PROMPT.lower()
    amounts = {r["amount_inr"] or r["heard_amount"] for r in rows} - {""}
    assert [a for a in amounts if re.search(rf"\b{a}\b", p)] == []
    items = {w for r in rows for w in re.split(r"[ +]+", r["item"].lower()) if len(w) > 3}
    assert [w for w in items if re.search(rf"\b{re.escape(w)}\b", p)] == []


async def test_verifier_fails_closed():
    for outcome in (fake.timeout_after_send(), fake.refused(), fake.ok_text("haan")):
        c, _, _ = mk(outcome)
        r = await Verifier(c, CFG).verify(b"OggS", "audio/ogg", time.monotonic() + 1.0)
        assert r.verdict.affirmation == "NONE", outcome


async def test_verifier_parses_yes_with_amount():
    c, _, _ = mk(fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200, "heard_item": "atta"}))
    r = await Verifier(c, CFG).verify(b"OggS", "audio/ogg", time.monotonic() + 3)
    assert (r.verdict.affirmation, r.verdict.heard_amount_inr) == ("YES", 200) and r.llm_result == "LlmOk"


async def test_prewarm_fills_cache_without_blocking():
    from app.voice.voice import Voice, audio_key
    from app.llm.client import GeminiClient, ListSink
    from app.llm import fake
    v = Voice(GeminiClient(fake.FakeTransport(fake.ok_audio(), fake.ok_audio()), ListSink()), CFG)
    v.prewarm(["Phir se boliye.", "Ek baar aur boliye."])
    import asyncio
    await asyncio.gather(*list(v._inflight.values()))
    assert v.cache.get(audio_key(CFG.tts_voice, "Phir se boliye.")) is not None
    from dataclasses import replace
    v.cfg = replace(CFG, tts_budget_s=0.0)                       # budget 0: cache hit still plays Gemini audio
    import time
    r = await v.speak("Phir se boliye.", time.monotonic() + 3)
    assert (r.tts, r.reason) == ("gemini", "cache")

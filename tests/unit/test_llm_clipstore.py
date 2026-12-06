"""GeminiClient policy with the fake transport (LLD section 9), and the clip store."""
from __future__ import annotations

import time

import pytest
from google.genai import types

from app.clipstore.store import ClipStore, InvalidClip, MemoryBackend
from app.llm import fake, prices
from app.llm.client import (GeminiClient, ListSink, LlmOk, LlmRequest, RateLimited, Refused,
                            SchemaInvalid, Timeout, Truncated, Unavailable)


def req(**kw):
    base = dict(op="verifier", model="gemini-3.5-flash-lite",
                contents=[types.Content(role="user", parts=[types.Part(text="x")])],
                config=types.GenerateContentConfig(), request_id="req_1", prompt_version="v1",
                audio_seconds=3.0)
    base.update(kw)
    return LlmRequest(**base)


def client(*script):
    t = fake.FakeTransport(*script)
    sink = ListSink()
    return GeminiClient(t, sink), t, sink


async def test_ok_json_parsed_and_one_usage_row():
    c, t, sink = client(fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200}))
    r = await c.call(req(expect_json=True), time.monotonic() + 3)
    assert isinstance(r, LlmOk) and r.parsed["heard_amount_inr"] == 200
    assert len(sink.rows) == 1 and sink.rows[0]["outcome"] == "ok" and sink.rows[0]["cost_usd"] > 0


async def test_slow_owner_turn_no_fallback_one_unknown_row():       # Design Review 6
    c, t, sink = client(fake.timeout_after_send())
    r = await c.call(req(op="owner_turn", fallback_model="gemini-3.8-flash"), time.monotonic() + 1.0)
    assert isinstance(r, Timeout)
    assert len(t.calls) == 1, "no fallback after a timeout"
    assert len(sink.rows) == 1 and sink.rows[0]["outcome"] == "unknown" and sink.rows[0]["cost_estimated"]


async def test_fast_fail_goes_to_fallback_once():
    c, t, sink = client(fake.rate_limited(), fake.ok_text("ok"))
    r = await c.call(req(op="owner_turn", fallback_model="gemini-3.8-flash"), time.monotonic() + 4)
    assert isinstance(r, LlmOk) and r.model == "gemini-3.8-flash"
    assert [m for m, _, _ in t.calls] == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
    assert [row["outcome"] for row in sink.rows] == ["error", "ok"]


async def test_fast_fail_twice_stops():
    c, t, sink = client(fake.server_error(), fake.server_error())
    r = await c.call(req(), time.monotonic() + 3)
    assert isinstance(r, Unavailable) and len(t.calls) == 2


async def test_no_retry_when_budget_short():
    c, t, sink = client(fake.rate_limited())
    r = await c.call(req(), time.monotonic() + 1.0)
    assert isinstance(r, RateLimited) and len(t.calls) == 1


@pytest.mark.parametrize("outcome,cls", [(fake.truncated(), Truncated), (fake.refused(), Refused)])
async def test_finish_reasons(outcome, cls):
    c, _, _ = client(outcome)
    assert isinstance(await c.call(req(), time.monotonic() + 3), cls)


async def test_non_json_is_schema_invalid():
    c, _, _ = client(fake.ok_text("haan ji"))
    assert isinstance(await c.call(req(expect_json=True), time.monotonic() + 3), SchemaInvalid)


def test_cost_matches_cost_tab():
    from datetime import date
    # Cost tab: Verifier 675 in / 60 out on 3.5 Flash-Lite = $0.00035
    c = prices.cost_usd("gemini-3.5-flash-lite", date(2026, 12, 5), input_tokens=675, output_tokens=60)
    assert round(c, 5) == 0.00035
    # TTS from 1 Jan 2027: 80 text in x $1 + 138 audio out x $12 = $0.001736 (Cost tab rounds to $0.00173)
    t = prices.cost_usd("gemini-3.8-flash-lite-tts", date(2027, 1, 2), input_tokens=80, output_tokens=138)
    assert abs(t - 0.001736) < 1e-9


async def test_clipstore_idempotent_and_validated():
    cs = ClipStore(MemoryBackend())
    a = await cs.put("shop_gupta", b"OggS" + b"x" * 100, "audio/ogg; codecs=opus")
    b = await cs.put("shop_gupta", b"OggS" + b"x" * 100, "audio/ogg")
    assert a.sha256 == b.sha256 and not a.already_stored and b.already_stored
    assert a.uri.endswith(f"clips/shop_gupta/{a.sha256}.opus")
    assert await cs.get("shop_gupta", a.sha256) is not None
    assert await cs.get("shop_other", a.sha256) is None          # same shop only
    with pytest.raises(InvalidClip):
        await cs.put("shop_gupta", b"x", "audio/mpeg")
    with pytest.raises(InvalidClip):
        await cs.put("shop_gupta", b"x" * (300 * 1024 + 1), "audio/webm")

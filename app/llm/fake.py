"""Fake LLM transport with scripted outcomes (LLD section 9).

Same interface as the real transport, so GeminiClient's policy (retries, fallback,
deadlines, usage rows) runs unchanged in tests.

Outcomes: ok_tool(name, args), ok_json(obj), ok_text(text), invalid_args(name, args),
two_tool_calls(), truncated(), refused(), rate_limited(), server_error(),
timeout_after_send(), slow(ms, then=outcome).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from google.genai import errors as genai_errors
from google.genai import types


def _usage(inp=1800, out=40, thinking=0):
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=inp, candidates_token_count=out, thoughts_token_count=thinking)


def _resp(parts: list[types.Part], finish="STOP", **usage) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=finish)],
        usage_metadata=_usage(**usage))


@dataclass
class Outcome:
    kind: str
    payload: Any = None
    delay_ms: int = 0
    then: "Outcome | None" = None


def ok_tool(name: str, args: dict) -> Outcome:
    return Outcome("ok_tool", (name, args))


def invalid_args(name: str, args: dict) -> Outcome:
    return Outcome("ok_tool", (name, args))       # valid shape, bad values: the validator rejects it


def two_tool_calls() -> Outcome:
    return Outcome("two_tool_calls")


def ok_json(obj: dict) -> Outcome:
    return Outcome("ok_json", obj)


def ok_text(text: str) -> Outcome:
    return Outcome("ok_text", text)


def ok_audio(data: bytes = b"RIFF....WAVEfake") -> Outcome:
    return Outcome("ok_audio", data)


def truncated() -> Outcome:
    return Outcome("truncated")


def refused() -> Outcome:
    return Outcome("refused")


def rate_limited() -> Outcome:
    return Outcome("rate_limited")


def server_error() -> Outcome:
    return Outcome("server_error")


def timeout_after_send() -> Outcome:
    return Outcome("slow", delay_ms=60_000)


def slow(ms: int, then: Outcome | None = None) -> Outcome:
    return Outcome("slow", delay_ms=ms, then=then or ok_text("ok"))


class FakeTransport:
    """Pops one scripted outcome per call; records (model, contents, config) of every call."""

    def __init__(self, *script: Outcome):
        self.script = list(script)
        self.calls: list[tuple[str, list, types.GenerateContentConfig]] = []

    async def __call__(self, model: str, contents: list, config: types.GenerateContentConfig):
        self.calls.append((model, contents, config))
        if not self.script:
            raise AssertionError("FakeTransport: no scripted outcome left")
        return await self._play(self.script.pop(0))

    async def _play(self, o: Outcome):
        if o.kind == "slow":
            await asyncio.sleep(o.delay_ms / 1000)
            return await self._play(o.then) if o.then else _resp([types.Part(text="late")])
        if o.kind == "ok_tool":
            name, args = o.payload
            return _resp([types.Part(function_call=types.FunctionCall(name=name, args=args))])
        if o.kind == "two_tool_calls":
            return _resp([types.Part(function_call=types.FunctionCall(name="propose_credit", args={})),
                          types.Part(function_call=types.FunctionCall(name="propose_payment", args={}))])
        if o.kind == "ok_json":
            return _resp([types.Part(text=json.dumps(o.payload))], inp=700, out=30)
        if o.kind == "ok_text":
            return _resp([types.Part(text=o.payload)])
        if o.kind == "ok_audio":
            return _resp([types.Part(inline_data=types.Blob(data=o.payload, mime_type="audio/wav"))], inp=20, out=75)
        if o.kind == "truncated":
            return _resp([types.Part(text="{\"affirm")], finish="MAX_TOKENS")
        if o.kind == "refused":
            return _resp([], finish="SAFETY")
        if o.kind == "rate_limited":
            raise genai_errors.ClientError(429, {"error": {"code": 429, "message": "Resource exhausted", "status": "RESOURCE_EXHAUSTED"}})
        if o.kind == "server_error":
            raise genai_errors.ServerError(503, {"error": {"code": 503, "message": "Unavailable", "status": "UNAVAILABLE"}})
        raise ValueError(o.kind)

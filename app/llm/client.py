"""GeminiClient: the only place that calls Gemini (LLD section 1, `llm`).

- Returns a typed result; no caller ever sees a raw provider error.
- SDK retries are off (HttpRetryOptions(attempts=1)); this module owns retries.
- Writes one usage row per attempt, failed attempts and timeouts included.
- Deadlines: each attempt gets (remaining budget - 0.5 s reply margin).
- Policy (HLD section 6, Design Review 6): primary -> on a fast-fail error (429 / 5xx /
  connection error, no tokens) one more call, on the fallback model when one is given,
  else on the same model if >= 1.2 s is left -> stop. After a timeout: stop.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Protocol

import httpx
from google.genai import errors as genai_errors
from google.genai import types

from app.llm import prices

log = logging.getLogger("bolkhata.llm")

REPLY_MARGIN_S = 0.5
MIN_BUDGET_FOR_RETRY_S = 1.2
REFUSAL_REASONS = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION", "IMAGE_SAFETY"}


# Per-request view of usage rows (demo overlay, cost_usd in the turn response). A task started
# inside the request, such as a hedge, copies the context, so its row lands here too.
USAGE_TAP: contextvars.ContextVar[list | None] = contextvars.ContextVar("usage_tap", default=None)


# ---------------------------------------------------------------- results
@dataclass(frozen=True)
class LlmOk:
    response: types.GenerateContentResponse
    parsed: Any = None            # JSON object when the request asked for a response schema
    model: str = ""


@dataclass(frozen=True)
class Truncated:
    model: str = ""


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class RateLimited:
    retry_after_s: float | None = None


@dataclass(frozen=True)
class Unavailable:
    detail: str = ""


@dataclass(frozen=True)
class Timeout:
    """Unknown outcome: the request may have been processed and billed."""


@dataclass(frozen=True)
class SchemaInvalid:
    detail: str = ""


@dataclass(frozen=True)
class BadRequest:
    """4xx other than 429: our request is wrong. Not retried; logged loudly."""
    code: int
    detail: str = ""


LlmResult = LlmOk | Truncated | Refused | RateLimited | Unavailable | Timeout | SchemaInvalid | BadRequest
FAST_FAIL = (RateLimited, Unavailable)


# ---------------------------------------------------------------- request
@dataclass
class LlmRequest:
    op: str                                   # owner_turn | verifier | tts | ...
    model: str
    contents: list[types.Content]
    config: types.GenerateContentConfig
    request_id: str = ""
    prompt_version: str = ""
    audio_seconds: float = 0.0
    fallback_model: str | None = None
    fallback_config: types.GenerateContentConfig | None = None
    hedge_model: str | None = None            # D19: the duplicate may differ from the primary
    hedge_config: types.GenerateContentConfig | None = None
    expect_json: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


Transport = Callable[[str, list[types.Content], types.GenerateContentConfig], Awaitable[types.GenerateContentResponse]]


class UsageSink(Protocol):
    async def write(self, row: dict[str, Any]) -> None: ...


class ListSink:
    def __init__(self):
        self.rows: list[dict[str, Any]] = []

    async def write(self, row: dict[str, Any]) -> None:
        self.rows.append(row)


class FirestoreSink:
    def __init__(self, db):
        self.db = db

    async def write(self, row: dict[str, Any]) -> None:
        try:
            await self.db.collection("usage").document(row["call_id"]).set(row)
        except Exception:                       # usage must never break the money path
            log.exception("usage row write failed")


def genai_transport(client) -> Transport:
    """Real transport: google-genai async client (Vertex AI, global endpoint)."""
    async def call(model: str, contents: list[types.Content], config: types.GenerateContentConfig):
        return await client.aio.models.generate_content(model=model, contents=contents, config=config)
    return call


def make_genai_client(project: str, location: str = "global"):
    from google import genai
    return genai.Client(vertexai=True, project=project, location=location,
                        http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)))


# ---------------------------------------------------------------- client
class GeminiClient:
    """One shared instance per process (app.llm.runtime). Decision Log D11: hedged calls."""

    def __init__(self, transport: Transport, usage: UsageSink,
                 clock: Callable[[], float] = time.monotonic,
                 today: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.transport = transport
        self.usage = usage
        self.clock = clock
        self.today = today
        self._background: set[asyncio.Task] = set()      # hedge losers still running
        self._t0: contextvars.ContextVar[float | None] = contextvars.ContextVar(f"call_t0_{id(self)}", default=None)

    async def call(self, req: LlmRequest, deadline: float, hedge_after_s: float | None = None) -> LlmResult:
        """deadline: absolute time on self.clock (time.monotonic by default).

        hedge_after_s (D11): if the first attempt has no answer by then, send one duplicate
        call on the same model and take the first good answer. At most 1 hedge. The loser keeps
        running in the background so its usage row is still written (it may be billed).
        A hedge replaces the same-model retry; the fallback model still applies on fast-fail."""
        hedged = False
        call_t0 = self.clock()
        self._t0.set(call_t0)
        if hedge_after_s is not None:
            first, hedged = await self._hedged(req, deadline, hedge_after_s)
        else:
            first = await self._attempt(req, req.model, req.config, deadline, attempt=1)
        if not isinstance(first, FAST_FAIL):
            return first
        remaining = deadline - self.clock()
        if req.fallback_model:
            if remaining - REPLY_MARGIN_S <= 0:
                return first
            return await self._attempt(req, req.fallback_model, req.fallback_config or req.config,
                                       deadline, attempt=3 if hedged else 2)
        if hedged or remaining < MIN_BUDGET_FOR_RETRY_S:
            return first
        await asyncio.sleep(random.uniform(0.05, 0.15))         # jitter (LLD section 3)
        return await self._attempt(req, req.model, req.config, deadline, attempt=2)

    async def _hedged(self, req: LlmRequest, deadline: float, hedge_after_s: float) -> tuple[LlmResult, bool]:
        t1 = asyncio.create_task(self._attempt(req, req.model, req.config, deadline, attempt=1))
        done, _ = await asyncio.wait({t1}, timeout=hedge_after_s)
        if done:
            return t1.result(), False
        if deadline - self.clock() - REPLY_MARGIN_S <= 0.3:     # no room for a useful duplicate
            log.warning("hedge skipped op=%s request_id=%s: %.2f s left", req.op, req.request_id,
                        deadline - self.clock())
            return await t1, False
        t2 = asyncio.create_task(self._attempt(req, req.hedge_model or req.model, req.hedge_config or req.config,
                                               deadline, attempt=2, hedge=True))
        pending = {t1, t2}
        last: LlmResult = Timeout()
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for d in done:
                r = d.result()
                if isinstance(r, LlmOk):
                    for t in pending:                           # keep the loser alive for its usage row
                        self._background.add(t)
                        t.add_done_callback(self._background.discard)
                    return r, True
                if not isinstance(last, LlmOk) and (isinstance(last, Timeout) or not isinstance(r, Timeout)):
                    last = r                                    # prefer a typed error over a timeout
        return last, True

    async def drain(self) -> None:
        """Wait for hedge losers (tests, shutdown)."""
        if self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    async def _attempt(self, req: LlmRequest, model: str, config: types.GenerateContentConfig,
                       deadline: float, attempt: int, hedge: bool = False) -> LlmResult:
        budget = deadline - self.clock() - REPLY_MARGIN_S
        call_id = f"call_{uuid.uuid4().hex[:16]}"
        started = self.clock()
        response: types.GenerateContentResponse | None = None
        if budget <= 0:
            result: LlmResult = Timeout()
        else:
            try:
                response = await asyncio.wait_for(self.transport(model, req.contents, config), timeout=budget)
                result = self._classify(response, req.expect_json, model)
            except asyncio.TimeoutError:
                result = Timeout()
            except genai_errors.ClientError as e:
                result = RateLimited(None) if e.code == 429 else BadRequest(e.code or 0, str(e.message or "")[:300])
            except genai_errors.ServerError as e:
                result = Unavailable(f"{e.code}")
            except (OSError, ConnectionError, httpx.TransportError) as e:
                result = Unavailable(type(e).__name__)
            except AssertionError:
                raise                                   # test scripts: never hide a broken fake
            except Exception as e:                      # noqa: BLE001  unknown SDK error: 503, not a crash
                log.exception("gemini unexpected error op=%s model=%s", req.op, model)
                result = Unavailable(type(e).__name__)
        latency_ms = int((self.clock() - started) * 1000)
        row = self._usage_row(req, model, attempt, call_id, response, result, latency_ms)
        row["hedge"] = hedge
        t0 = self._t0.get()
        row["sent_after_ms"] = int((started - t0) * 1000) if t0 is not None else 0   # when this attempt was sent
        tap = USAGE_TAP.get()
        if tap is not None:
            tap.append(row)
        await self.usage.write(row)
        if isinstance(result, BadRequest):
            log.error("gemini bad request op=%s model=%s code=%s %s", req.op, model, result.code, result.detail)
        return result

    @staticmethod
    def _classify(resp: types.GenerateContentResponse, expect_json: bool, model: str) -> LlmResult:
        pf = getattr(resp, "prompt_feedback", None)
        if pf is not None and getattr(pf, "block_reason", None):
            return Refused(str(pf.block_reason))
        if not resp.candidates:
            return SchemaInvalid("no candidates")
        fr = resp.candidates[0].finish_reason
        fr_name = getattr(fr, "value", fr) or "MISSING"
        if fr_name == "MAX_TOKENS":
            return Truncated(model)
        if fr_name in REFUSAL_REASONS:
            return Refused(fr_name)
        if fr_name == "MALFORMED_FUNCTION_CALL":
            return SchemaInvalid("malformed function call")
        if fr_name != "STOP":
            log.warning("gemini finish_reason=%s model=%s", fr_name, model)
            return SchemaInvalid(f"finish_reason {fr_name}")
        parsed = None
        if expect_json:
            try:
                parsed = json.loads(resp.text or "")
            except (ValueError, TypeError):
                return SchemaInvalid("response is not JSON")
            if not isinstance(parsed, dict):
                return SchemaInvalid("response is not a JSON object")
        return LlmOk(resp, parsed, model)

    def _usage_row(self, req: LlmRequest, model: str, attempt: int, call_id: str,
                   resp: types.GenerateContentResponse | None, result: LlmResult, latency_ms: int) -> dict:
        um = getattr(resp, "usage_metadata", None) if resp is not None else None
        inp = (um.prompt_token_count or 0) if um else 0
        cached = (um.cached_content_token_count or 0) if um else 0
        out = (um.candidates_token_count or 0) if um else 0
        thinking = (um.thoughts_token_count or 0) if um else 0
        estimated = False
        if um is None and isinstance(result, Timeout):
            # Unknown outcome is counted as billed (HLD section 5.1): estimate the input side.
            inp = int(req.audio_seconds * prices.AUDIO_TOKENS_PER_SECOND) + req.extra.get("text_tokens_estimate", 0)
            estimated = True
        cost = prices.cost_usd(model, self.today().date(), input_tokens=inp, cached_tokens=cached,
                               output_tokens=out, thinking_tokens=thinking) if (um or estimated) else 0.0
        if um is None and not estimated:
            outcome = "error"               # 4xx/5xx are not charged (pricing page)
        else:
            outcome = {LlmOk: "ok", Timeout: "unknown"}.get(type(result), type(result).__name__.lower())
        fr = None
        if resp is not None and resp.candidates:
            fr = getattr(resp.candidates[0].finish_reason, "value", resp.candidates[0].finish_reason)
        return {
            "call_id": call_id, "request_id": req.request_id, "op": req.op, "model": model,
            "prompt_version": req.prompt_version, "attempt": attempt, "input_tokens": inp,
            "cached_tokens": cached, "output_tokens": out, "thinking_tokens": thinking,
            "audio_seconds": req.audio_seconds, "cost_usd": round(cost, 8), "cost_estimated": estimated,
            "finish_reason": fr, "latency_ms": latency_ms, "outcome": outcome,
            "result": type(result).__name__, "created_at": self.today(),
        }

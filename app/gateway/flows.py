"""Request flows that orchestrate modules (Decision Log D11).

The clip upload + hash runs in parallel with the model call. The ledger write waits for
both, so HLD invariant 4 still holds: no entry points to a clip whose bytes aren't stored.
If the upload fails, nothing is written, even if the model already answered.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.clipstore.store import ClipRef, ClipStore, ClipUnavailable, check_clip
from app.ledger import speech
from app.ledger.hashing import sha256_bytes
from app.ledger.store import Ledger, to_response
from app.results import Conflict, Duplicate, Invalid, Ok, Unavailable
from app.verifier.verifier import Verifier
from app.voice.voice import Voice


@dataclass
class Timings:
    t0: float = field(default_factory=time.monotonic)
    hops: dict[str, int] = field(default_factory=dict)

    def mark(self, name: str, since: float) -> None:
        self.hops[name] = int((time.monotonic() - since) * 1000)

    def total(self) -> int:
        return int((time.monotonic() - self.t0) * 1000)


async def upload_with(clips: ClipStore, shop_id: str, audio: bytes, mime: str,
                      work: Callable[[], Awaitable[Any]], timings: Timings, work_name: str):
    """Run the upload and `work` (a model call) at the same time. Returns (ClipRef | Exception, work result)."""
    async def up():
        s = time.monotonic()
        try:
            return await clips.put(shop_id, audio, mime)
        finally:
            timings.mark("upload", s)

    async def model():
        s = time.monotonic()
        try:
            return await work()
        finally:
            timings.mark(work_name, s)

    up_r, work_r = await asyncio.gather(up(), model(), return_exceptions=True)
    if isinstance(work_r, BaseException):
        raise work_r
    return up_r, work_r


@dataclass
class ConfirmDeps:
    ledger: Ledger
    clips: ClipStore
    verifier: Verifier
    voice: Voice
    deadline_s: float = 3.0


async def confirm_credit(d: ConfirmDeps, shop_id: str, proposal_id: str, op_id: str, audio: bytes,
                         mime: str, request_id: str = "", tap: list | None = None) -> dict[str, Any]:
    """POST /v1/proposals/{id}/confirm (Service Contracts section 1)."""
    from app.llm.client import USAGE_TAP
    if tap is not None:
        USAGE_TAP.set(tap)
    timings = Timings()
    deadline = timings.t0 + d.deadline_s
    try:
        base = check_clip(audio, mime)
    except Exception as e:                                   # InvalidClip
        return {"error": "invalid_audio", "detail": str(e), "status": 400}
    fingerprint = sha256_bytes(audio)
    began = await d.ledger.receipts.begin(shop_id, op_id, fingerprint)
    if isinstance(began, Duplicate):
        return {**(began.saved or {}), "duplicate": True, "status": 200}
    if isinstance(began, Conflict):
        return {"error": began.reason, "status": 409}

    clip_r, vr = await upload_with(d.clips, shop_id, audio, base,
                                   lambda: d.verifier.verify(audio, base, deadline, request_id),
                                   timings, "verifier")
    if isinstance(clip_r, BaseException):
        await d.ledger.receipts.abandon(shop_id, op_id)
        dep = "store" if isinstance(clip_r, ClipUnavailable) else type(clip_r).__name__
        return {"error": "unavailable", "dependency": dep, "text": speech.NOT_SAVED_TEXT, "status": 503}
    assert isinstance(clip_r, ClipRef)

    s = time.monotonic()
    result = await d.ledger.commit_credit(shop_id, proposal_id, vr.verdict, clip_r.sha256, op_id)
    timings.mark("commit", s)
    if isinstance(result, Unavailable):
        await d.ledger.receipts.abandon(shop_id, op_id)
        return {"error": "unavailable", "dependency": result.dependency, "text": speech.NOT_SAVED_TEXT, "status": 503}
    body = to_response(result)
    if isinstance(result, Conflict):
        text = {"expired": speech.EXPIRED_TEXT, "clip_reused": speech.CLIP_REUSED_TEXT}.get(result.reason, speech.RETRY_TEXT)
        body.update({"text": text, "status": 409})
    elif isinstance(result, (Invalid,)) or not isinstance(result, Ok):
        body.update({"text": speech.RETRY_TEXT, "status": 404 if type(result).__name__ == "NotFound" else 400})
    else:
        body["status"] = 200

    s = time.monotonic()
    spoken = await d.voice.speak(body.get("text", ""), deadline, request_id)
    timings.mark("tts", s)
    body.update({"audio_url": f"/v1/audio/{spoken.audio_id}" if spoken.audio_id else None,
                 "tts": spoken.tts, "tts_reason": spoken.reason, "verifier_result": vr.llm_result,
                 "request_id": request_id, "timings_ms": {**timings.hops, "total": timings.total()}})
    return body


# ---------------------------------------------------------------- owner turn
@dataclass
class TurnDeps:
    ledger: Ledger
    clips: ClipStore
    owner: Any                      # app.agent.owner.OwnerAgent
    voice: Voice
    deadline_s: float = 4.0
    notifier: Any = None            # app.notifier.service.Notifier (send_proof)


LLM_FAIL_STATUS = {"RateLimited": 429}


async def owner_turn(d: TurnDeps, shop_id: str, op_id: str, audio: bytes, mime: str,
                     request_id: str = "", audio_seconds: float = 0.0, tap: list | None = None) -> dict[str, Any]:
    """POST /v1/turns (Service Contracts section 1).

    The upload starts first and runs in parallel with the agent. propose_* waits for it before
    writing. The hedge (D11) duplicates only the model call; the tool runs once; and the ledger
    derives the proposal id from (shop, op_id), so a repeated turn returns the same proposal."""
    from app.agent.owner import Turn
    from app.llm.client import USAGE_TAP, Timeout

    timings = Timings()
    deadline = timings.t0 + d.deadline_s
    try:
        base = check_clip(audio, mime)
    except Exception as e:                                   # InvalidClip
        return {"error": "invalid_audio", "detail": str(e), "status": 400}
    sha = sha256_bytes(audio)
    s = time.monotonic()
    began = await d.ledger.receipts.begin(shop_id, op_id, sha)
    timings.mark("receipt", s)
    if isinstance(began, Duplicate):
        return {**(began.saved or {}), "duplicate": True, "status": 200}
    if isinstance(began, Conflict):
        return {"error": began.reason, "status": 409}

    tap = [] if tap is None else tap
    USAGE_TAP.set(tap)

    async def up():
        s = time.monotonic()
        try:
            return await d.clips.put(shop_id, audio, base)
        finally:
            timings.mark("upload", s)

    if not audio_seconds:            # Opus at ~24 kbit/s; used only to estimate the cost of a timed-out call
        audio_seconds = min(15.0, len(audio) * 8 / 24000)
    turn = Turn(shop_id=shop_id, op_id=op_id, request_id=request_id, deadline=deadline,
                owner_sha256=sha, ledger=d.ledger, upload=asyncio.create_task(up()),
                audio_seconds=audio_seconds, t0=timings.t0, notifier=d.notifier)
    s = time.monotonic()
    try:
        await asyncio.wait_for(d.owner.run(turn, audio, base), timeout=max(0.1, deadline - time.monotonic() + 0.3))
    except asyncio.TimeoutError:
        turn.failure = turn.failure or Timeout()
    timings.mark("agent", s)
    await turn.wait_upload()                                  # never leave the upload dangling

    if turn.failure is not None or (turn.outcome or {}).get("status", 200) >= 500:
        await d.ledger.receipts.abandon(shop_id, op_id)
        if turn.failure is not None:
            name = type(turn.failure).__name__
            body = {"error": "unavailable", "dependency": "llm", "llm_result": name, "text": speech.RETRY_TEXT,
                    "status": LLM_FAIL_STATUS.get(name, 503)}
            if name == "RateLimited":
                body["retry_after_s"] = getattr(turn.failure, "retry_after_s", None) or 2
        else:
            body = dict(turn.outcome)
    else:
        body = dict(turn.outcome or {"kind": "answer", "text": speech.OUT_OF_SCOPE_TEXT, "status": 200})
        if body.get("kind") != "proposal" or body.get("duplicate"):
            saved = {k: v for k, v in body.items() if k != "status"}
            await d.ledger.receipts.finish(shop_id, op_id, saved)   # proposals are marked DONE in their own transaction

    s = time.monotonic()
    spoken = await d.voice.speak(body.get("text", ""), deadline, request_id)
    timings.mark("tts", s)
    body.update({"audio_url": f"/v1/audio/{spoken.audio_id}" if spoken.audio_id else None,
                 "tts": spoken.tts, "tts_reason": spoken.reason, "tool": turn.tool_name,
                 "name_heard": (turn.tool_args or {}).get("name_heard"),
                 "amount_words": (turn.tool_args or {}).get("amount_words"),
                 "model_steps": turn.model_steps, "request_id": request_id,
                 "cost_usd": round(sum(r.get("cost_usd", 0) for r in tap), 6),
                 "timings_ms": {**timings.hops, **turn.hops, "total": timings.total()}})
    return body


# ---------------------------------------------------------------- owner decisions (no audio)
def status_for(result: Any) -> int:
    name = type(result).__name__
    return {"Ok": 200, "NotFound": 404, "Conflict": 409, "Invalid": 400, "Unavailable": 503}.get(name, 500)


CONFLICT_TEXT = {"expired": speech.EXPIRED_TEXT, "clip_reused": speech.CLIP_REUSED_TEXT}


async def owner_decision(ledger: Ledger, voice: Voice, shop_id: str, proposal_id: str, op_id: str,
                         kind: str, yes: bool = False, request_id: str = "", deadline_s: float = 3.0) -> dict[str, Any]:
    """POST /v1/proposals/{id}/save-unconfirmed (kind="unconfirmed") and
    POST /v1/proposals/{id}/owner-decision (kind="payment", yes=bool)."""
    timings = Timings()
    deadline = timings.t0 + deadline_s
    fingerprint = sha256_bytes(f"{kind}|{proposal_id}|{yes}".encode())
    began = await ledger.receipts.begin(shop_id, op_id, fingerprint)
    if isinstance(began, Duplicate):
        return {**(began.saved or {}), "duplicate": True, "status": 200}
    if isinstance(began, Conflict):
        return {"error": began.reason, "status": 409}
    s = time.monotonic()
    if kind == "unconfirmed":
        result = await ledger.commit_unconfirmed(shop_id, proposal_id, op_id)
    else:
        result = await ledger.decide_payment(shop_id, proposal_id, yes, op_id)
    timings.mark("commit", s)
    status = status_for(result)
    if status in (404, 503) or status == 500:
        await ledger.receipts.abandon(shop_id, op_id)        # nothing durable happened
    body = to_response(result)
    if isinstance(result, Conflict):
        body["text"] = CONFLICT_TEXT.get(result.reason, speech.RETRY_TEXT)
    elif status == 503:
        body.update({"error": "unavailable", "dependency": getattr(result, "dependency", "store"),
                     "text": speech.NOT_SAVED_TEXT})
    elif status != 200:
        body.setdefault("text", speech.RETRY_TEXT)
    body["status"] = status
    s = time.monotonic()
    spoken = await voice.speak(body.get("text", ""), deadline, request_id)
    timings.mark("tts", s)
    body.update({"audio_url": f"/v1/audio/{spoken.audio_id}" if spoken.audio_id else None,
                 "tts": spoken.tts, "tts_reason": spoken.reason, "request_id": request_id,
                 "timings_ms": {**timings.hops, "total": timings.total()}})
    return body

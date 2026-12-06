"""Voice out (Decision Log D12): read-back audio without ever blocking the owner.

- The sentence is always built by code (ledger.speech). The response always carries it as text.
- Gemini TTS gets a short budget (TTS_BUDGET_S, default 0.8 s, capped by the request deadline).
  If audio is ready in time, the PWA plays it. If TTS is slow, refused (e.g. PROHIBITED_CONTENT,
  seen 4 Dec on a normal payment sentence) or down, the response says tts="browser" and the PWA
  speaks the same text at once with speechSynthesis (hi-IN).
- A slow TTS call keeps running in the background and fills the cache, so the next time the
  same sentence ("Phir se boliye", "Ho gaya ...") is instant.
- Refusals are counted: every TTS attempt writes a usage row (op=tts, outcome=refused).
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass

from google.genai import types

from app.config import Settings, settings as default_settings
from app.llm.client import GeminiClient, LlmOk, LlmRequest, Refused


@dataclass(frozen=True)
class SpeakResult:
    text: str
    audio_id: str | None       # GET /v1/audio/{audio_id} when set
    tts: str                   # "gemini" | "browser"
    reason: str                # ok | cache | slow | refused | down
    ms: int


class AudioCache:
    """Derived data (re-renderable from text): per-instance LRU."""

    def __init__(self, max_items: int = 300):
        self.items: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self.max_items = max_items

    def get(self, key: str) -> tuple[bytes, str] | None:
        v = self.items.get(key)
        if v is not None:
            self.items.move_to_end(key)
        return v

    def put(self, key: str, data: bytes, mime: str) -> None:
        self.items[key] = (data, mime)
        self.items.move_to_end(key)
        while len(self.items) > self.max_items:
            self.items.popitem(last=False)


def audio_key(voice: str, text: str) -> str:
    return hashlib.sha256(f"{voice}|{text}".encode("utf-8")).hexdigest()[:24]


class Voice:
    def __init__(self, client: GeminiClient, cfg: Settings = default_settings, cache: AudioCache | None = None):
        self.client = client
        self.cfg = cfg
        self.cache = cache or AudioCache()
        self._inflight: dict[str, asyncio.Task] = {}

    def _request(self, text: str, request_id: str) -> LlmRequest:
        cfg = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(voice=self.cfg.tts_voice)))
        return LlmRequest(op="tts", model=self.cfg.model_tts, request_id=request_id,
                          prompt_version=self.cfg.prompt_version, config=cfg,
                          contents=[types.Content(role="user", parts=[types.Part(text=text)])])

    async def _render(self, key: str, text: str, request_id: str):
        # Own deadline: a slow render may finish after the reply and still fill the cache.
        r = await self.client.call(self._request(text, request_id), time.monotonic() + 15)
        if isinstance(r, LlmOk):
            part = r.response.candidates[0].content.parts[0]
            if part.inline_data and part.inline_data.data:
                self.cache.put(key, part.inline_data.data, part.inline_data.mime_type or "audio/wav")
        return r

    async def speak(self, text: str, deadline: float, request_id: str = "") -> SpeakResult:
        t0 = time.monotonic()
        key = audio_key(self.cfg.tts_voice, text)
        if self.cache.get(key):
            return SpeakResult(text, key, "gemini", "cache", 0)
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._render(key, text, request_id))
            self._inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
        budget = max(0.0, min(self.cfg.tts_budget_s, deadline - time.monotonic() - 0.1))
        done, _ = await asyncio.wait({task}, timeout=budget)
        ms = int((time.monotonic() - t0) * 1000)
        if not done:
            return SpeakResult(text, None, "browser", "slow", ms)
        r = task.result()
        if self.cache.get(key):
            return SpeakResult(text, key, "gemini", "ok", ms)
        return SpeakResult(text, None, "browser", "refused" if isinstance(r, Refused) else "down", ms)

    def prewarm(self, texts: list[str], request_id: str = "prewarm") -> None:
        """Render fixed sentences in the background so they play in the Gemini voice even when
        TTS_BUDGET_S is 0 (measured 5 Dec: TTS p50 ~1.5 s never fits a 0.8 s budget)."""
        for text in texts:
            key = audio_key(self.cfg.tts_voice, text)
            if self.cache.get(key) or key in self._inflight:
                continue
            task = asyncio.create_task(self._render(key, text, request_id))
            self._inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))

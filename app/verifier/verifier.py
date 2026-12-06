"""Verifier: customer clip -> Verdict (LLD section 1, `verifier`; Service Contracts section 3).

- The request holds only the rules and the audio. The proposal's item and amount are never sent
  (Design Review finding 1), so the model can't echo them. Code compares amounts (ledger).
- Fails closed: any non-Ok model result becomes affirmation NONE, which can only Retry.
- gemini-3.5-flash-lite, thinking MINIMAL, JSON schema, output cap 160 (D9), hedged (D11).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from google.genai import types

from app.config import Settings, settings as default_settings
from app.llm.client import GeminiClient, LlmOk, LlmRequest
from app.verifier.schema import RESPONSE_SCHEMA, Verdict

PROMPT = (Path(__file__).resolve().parents[2] / "prompts" / "verifier.md").read_text(encoding="utf-8")


@dataclass(frozen=True)
class VerifyResult:
    verdict: Verdict
    llm_result: str            # LlmOk | Timeout | ... (for timings and the overlay)
    latency_ms: int


def build_request(audio: bytes, mime: str, cfg: Settings, request_id: str = "", audio_seconds: float = 0.0) -> LlmRequest:
    config = types.GenerateContentConfig(
        system_instruction=PROMPT,
        response_mime_type="application/json",
        response_json_schema=RESPONSE_SCHEMA,
        thinking_config=types.ThinkingConfig(thinking_level=cfg.model_verifier_thinking),
        max_output_tokens=cfg.verifier_max_output_tokens,
    )
    contents = [types.Content(role="user", parts=[
        types.Part.from_bytes(data=audio, mime_type=mime),
        types.Part(text="Classify this reply."),
    ])]
    return LlmRequest(op="verifier", model=cfg.model_verifier, contents=contents, config=config,
                      request_id=request_id, prompt_version=cfg.prompt_version, audio_seconds=audio_seconds,
                      expect_json=True, extra={"text_tokens_estimate": 600})


class Verifier:
    def __init__(self, client: GeminiClient, cfg: Settings = default_settings):
        self.client = client
        self.cfg = cfg

    async def verify(self, audio: bytes, mime: str, deadline: float, request_id: str = "",
                     audio_seconds: float = 0.0) -> VerifyResult:
        t0 = time.monotonic()
        req = build_request(audio, mime, self.cfg, request_id, audio_seconds)
        r = await self.client.call(req, deadline, hedge_after_s=self.cfg.hedge_after_s)
        verdict = Verdict.from_json(r.parsed) if isinstance(r, LlmOk) and r.parsed else Verdict.unclear()
        return VerifyResult(verdict, type(r).__name__, int((time.monotonic() - t0) * 1000))

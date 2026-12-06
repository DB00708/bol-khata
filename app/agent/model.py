"""ADK model wrapper that sends the owner turn through the shared GeminiClient.

Why (Decision Log D11 + Divyansh's rule of 5 Dec): hedging must duplicate only the model
call, never the tool. ADK calls generate_content_async once per model step; this wrapper
asks GeminiClient.call (hedged duplicate, fallback model on fast-fail, a usage row per
attempt) and yields exactly ONE response, the winner. ADK then executes the tool once on
that response. The hedge loser's response is dropped; only its usage row remains.

A response with two or more tool calls is refused (LLD: exactly one tool per turn).
Any non-Ok result is raised as TurnFailed, which the owner-turn runner catches.
"""
from __future__ import annotations

import contextvars
import time
from typing import Any, AsyncGenerator

from google.adk.models.base_llm import BaseLlm
from google.adk.models._capabilities import LlmCapabilities
from google.adk.models.llm_request import LlmRequest as AdkRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from app.llm.client import LlmOk, LlmRequest, SchemaInvalid


class TurnFailed(Exception):
    def __init__(self, result: Any):
        super().__init__(type(result).__name__)
        self.result = result


# Set by the owner-turn runner for the duration of one turn (see app.agent.owner.Turn).
TURN: contextvars.ContextVar[Any] = contextvars.ContextVar("owner_turn")


def tool_calls(response) -> list:
    cands = response.candidates or []
    parts = (cands[0].content.parts or []) if cands and cands[0].content else []
    return [p.function_call for p in parts if getattr(p, "function_call", None)]


class HedgedGemini(BaseLlm):
    client: Any                       # app.llm.client.GeminiClient (shared per process)
    fallback_model: str | None = None
    hedge_after_s: float | None = None
    prompt_version: str = ""
    hedge_model: str | None = None              # D19
    hedge_thinking: str | None = None           # D19: e.g. MINIMAL for a faster, diverse duplicate

    @property
    def capabilities(self) -> LlmCapabilities:
        return LlmCapabilities(output_schema_and_tools=False)

    async def generate_content_async(self, llm_request: AdkRequest, stream: bool = False
                                     ) -> AsyncGenerator[LlmResponse, None]:
        self._maybe_append_user_content(llm_request)
        turn = TURN.get()
        req = LlmRequest(op="owner_turn", model=llm_request.model or self.model,
                         contents=llm_request.contents, config=llm_request.config,
                         request_id=turn.request_id, prompt_version=self.prompt_version,
                         audio_seconds=turn.audio_seconds, fallback_model=self.fallback_model,
                         extra={"text_tokens_estimate": 800})   # measured ~750 prompt tokens + tool schemas
        if self.hedge_model or self.hedge_thinking:
            hc = llm_request.config.model_copy(deep=True)
            if self.hedge_thinking:
                hc.thinking_config = types.ThinkingConfig(thinking_level=self.hedge_thinking)
            req.hedge_model, req.hedge_config = self.hedge_model or None, hc
        if getattr(turn, "warmup", False):        # ADK pipeline warm-up: no model call, no cost
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="ok")]))
            return
        turn.model_steps += 1
        turn.hops.setdefault("model_sent_at", int((time.monotonic() - turn.t0) * 1000))
        r = await self.client.call(req, turn.deadline, hedge_after_s=self.hedge_after_s)
        if not isinstance(r, LlmOk):
            raise TurnFailed(r)
        if len(tool_calls(r.response)) > 1:
            raise TurnFailed(SchemaInvalid("two tool calls"))
        turn.model_used = r.model
        yield LlmResponse.create(r.response)

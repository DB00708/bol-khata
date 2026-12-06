"""One shared GeminiClient per process, warmed up at startup (Decision Log D11).

The first call of a process paid ~4.6 s for connection and auth setup (measured 4 Dec);
a tiny warm-up call at startup moves that cost off the first customer.
"""
from __future__ import annotations

import logging
import time

from google.genai import types

from app.config import settings
from app.llm.client import (FirestoreSink, GeminiClient, LlmOk, LlmRequest, Truncated, UsageSink, genai_transport,
                            make_genai_client)

log = logging.getLogger("bolkhata.llm")
_client: GeminiClient | None = None


def get_client(usage: UsageSink | None = None) -> GeminiClient:
    global _client
    if _client is None:
        if usage is None:
            from google.cloud import firestore
            usage = FirestoreSink(firestore.AsyncClient(project=settings.project))
        _client = GeminiClient(genai_transport(make_genai_client(settings.project, "global")), usage)
    return _client


def set_client(client: GeminiClient | None) -> None:
    """Tests inject a client with a fake transport."""
    global _client
    _client = client


async def warm_up(client: GeminiClient) -> bool:
    """One-token call on the Verifier model: opens the connection and fetches the token."""
    req = LlmRequest(op="warmup", model=settings.model_verifier, prompt_version="warmup",
                     contents=[types.Content(role="user", parts=[types.Part(text="ok")])],
                     config=types.GenerateContentConfig(
                         max_output_tokens=8,
                         thinking_config=types.ThinkingConfig(thinking_level=settings.model_verifier_thinking)))
    r = await client.call(req, time.monotonic() + 10)
    ok = isinstance(r, (LlmOk, Truncated))      # an 8-token cap ends in MAX_TOKENS: the connection is warm
    log.info("gemini warm-up %s (%s)", "ok" if ok else "failed", type(r).__name__)
    return ok

"""Model prices in USD per 1M tokens, read from the pricing page on 4 Dec 2026
(https://cloud.google.com/model-garden/pricing, global endpoint, Standard tier).

Cost tab section 1. Text output prices include reasoning (thinking) tokens.
Audio input is 25 tokens per second (same page, "Token Conversion Rates").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

AUDIO_TOKENS_PER_SECOND = 25
PRICE_CHANGE = date(2027, 1, 1)


@dataclass(frozen=True)
class Price:
    input: float          # text, image, video, audio input (TTS: text input)
    cached: float         # cached input
    output: float         # text output incl. reasoning (TTS: audio output)


# (price through 31 Dec 2026, price from 1 Jan 2027)
PRICES: dict[str, tuple[Price, Price]] = {
    "gemini-3.5-flash-lite": (Price(0.30, 0.03, 2.50), Price(0.30, 0.03, 2.50)),
    "gemini-3.8-flash": (Price(0.75, 0.075, 3.75), Price(1.50, 0.15, 7.50)),
    "gemini-3.8-flash-lite-tts": (Price(0.50, 0.50, 6.00), Price(1.00, 1.00, 12.00)),
}
# Note: the page shows no cached-input price for 3.8 Flash; 10% of input is assumed (Cost tab).


def price_for(model: str, on: date) -> Price | None:
    pair = PRICES.get(model)
    if pair is None:
        return None
    return pair[1] if on >= PRICE_CHANGE else pair[0]


def cost_usd(model: str, on: date, *, input_tokens: int, cached_tokens: int = 0,
             output_tokens: int = 0, thinking_tokens: int = 0) -> float:
    p = price_for(model, on)
    if p is None:
        return 0.0
    fresh = max(0, input_tokens - cached_tokens)
    return (fresh * p.input + cached_tokens * p.cached + (output_tokens + thinking_tokens) * p.output) / 1e6

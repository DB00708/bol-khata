"""Payment proof by UPI screenshot (flow.md section 5). The model only READS the screenshot;
code decides. These are consistency checks, not bank verification: the owner can always Undo.

Read: one Gemini call (gemini-3.5-flash-lite, image input, JSON schema), the same call shape as
the Verifier (Part.from_bytes + response_json_schema).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from google.genai import types

from app.config import Settings, settings as default_settings
from app.llm.client import GeminiClient, LlmOk, LlmRequest

IST = timezone(timedelta(hours=5, minutes=30))

SCHEMA = {
    "type": "object",
    "properties": {
        "readable": {"type": "boolean", "description": "true only if this is a UPI payment screen you can read"},
        "payee_vpa": {"type": "string", "nullable": True, "description": "UPI id paid TO, e.g. name@ybl"},
        "payee_name": {"type": "string", "nullable": True},
        "amount_inr": {"type": "number", "nullable": True, "description": "amount paid in rupees"},
        "status": {"type": "string", "nullable": True, "description": "as shown: success, completed, paid, pending, failed"},
        "utr_or_txn_id": {"type": "string", "nullable": True, "description": "UPI transaction id / UTR / reference no., digits and letters only"},
        "datetime": {"type": "string", "nullable": True, "description": "payment time as ISO 8601, e.g. 2026-12-06T12:41:00+05:30"},
        "app": {"type": "string", "nullable": True, "description": "UPI app, e.g. PhonePe, Google Pay, Paytm"},
    },
    "required": ["readable"],
}

PROMPT = ("You read a screenshot of a UPI payment app. Copy what the screen shows into the JSON fields. "
          "Do not guess: use null for anything not visible. readable=false if it is not a payment screen.")

OK_STATUS = {"success", "successful", "completed", "paid", "payment successful", "transaction successful"}


def build_request(image: bytes, mime: str, cfg: Settings, request_id: str = "") -> LlmRequest:
    config = types.GenerateContentConfig(
        system_instruction=PROMPT, response_mime_type="application/json", response_json_schema=SCHEMA,
        thinking_config=types.ThinkingConfig(thinking_level=cfg.model_verifier_thinking), max_output_tokens=400)
    contents = [types.Content(role="user", parts=[types.Part.from_bytes(data=image, mime_type=mime),
                                                  types.Part(text="Read this payment screenshot.")])]
    return LlmRequest(op="screenshot", model=cfg.model_verifier, contents=contents, config=config,
                      request_id=request_id, expect_json=True)


class ScreenshotReader:
    def __init__(self, client: GeminiClient, cfg: Settings = default_settings):
        self.client, self.cfg = client, cfg

    async def read(self, image: bytes, mime: str, deadline: float) -> dict | None:
        r = await self.client.call(build_request(image, mime, self.cfg), deadline)
        return r.parsed if isinstance(r, LlmOk) and isinstance(r.parsed, dict) else None


def norm_vpa(v: Any) -> str:
    return re.sub(r"\s+", "", str(v or "")).lower()


def parse_time(s: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=IST)


def utr_ok(s: Any) -> bool:
    s = str(s or "")
    return bool(re.fullmatch(r"\d{12}", s) or re.fullmatch(r"[A-Za-z0-9]{10,35}", s))


def norm_name(v: Any) -> str:
    return " ".join(re.sub(r"[^a-z ]", " ", str(v or "").lower()).split())


def payee_ok(fields: dict, vpa: str, payee_names: list[str] | tuple = ()) -> bool:
    """The UPI id on the screenshot equals the shop's. Many apps (e.g. CRED) show only the payee's
    bank-registered name: then that name must equal one the shop registered. A different UPI id fails."""
    shown = norm_vpa(fields.get("payee_vpa"))
    if shown:
        return bool(vpa) and shown == norm_vpa(vpa)
    name = norm_name(fields.get("payee_name"))
    return bool(name) and name in {norm_name(n) for n in payee_names if n}


def check(fields: dict | None, *, vpa: str, amount_paise: int, opened_at: datetime | None, now: datetime,
          utr_used: bool, image_used: bool, max_age: timedelta = timedelta(hours=48),
          payee_names: list[str] | tuple = ()) -> list[str]:
    """Names of the checks that failed ([] = all pass). Code decides; the model only read the fields."""
    if not fields or not fields.get("readable"):
        return ["unreadable"]
    bad = []
    if str(fields.get("status") or "").strip().lower() not in OK_STATUS:
        bad.append("status")
    if not payee_ok(fields, vpa, payee_names):
        bad.append("payee")
    amt = fields.get("amount_inr")
    if not isinstance(amt, (int, float)) or round(amt * 100) != amount_paise:
        bad.append("amount")
    t = parse_time(fields.get("datetime"))
    if t is None or t > now + timedelta(minutes=5) or now - t > max_age or (
            opened_at is not None and t < opened_at - timedelta(minutes=2)):
        bad.append("time")
    if not utr_ok(fields.get("utr_or_txn_id")):
        bad.append("txn_id")
    elif utr_used:
        bad.append("txn_id_reused")
    if image_used:
        bad.append("image_reused")
    return bad


REASON_TEXT = {"unreadable": "screenshot padha nahi gaya", "status": "status", "payee": "UPI id",
               "amount": "amount", "time": "time", "txn_id": "transaction id", "txn_id_reused": "transaction id pehle use hua",
               "image_reused": "same screenshot pehle aaya", "no_link": "haal ka koi Pay link nahi",
               "nothing_due": "kuch baaki nahi tha"}

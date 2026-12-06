"""Bol Khata agent for the Gemini Enterprise web app (HLD 5.3; Service Contracts section 1).

Deployed to Agent Runtime and registered in the Gemini Enterprise app. This surface gets
read-only tools plus send_proof and send_reminder; credit and payment writes need clips at
the counter, so they stay in the PWA.

Every tool calls bolkhata-api with a Google ID token for this agent's service account and
`X-GE-User: <the Gemini Enterprise user's email>`. The API maps the email to one shop
(`ge_users` allow-list) and runs the D18 name check. Every number the user reads comes from
the `say` sentence that code built, never from the model's own wording.
"""
from __future__ import annotations

import logging
import os
import time
import uuid

import httpx
from google.adk.agents import LlmAgent
from google.adk.tools.tool_context import ToolContext
from google.genai import types

log = logging.getLogger("bolkhata.ge_agent")
API = os.environ.get("BOLKHATA_API", "").rstrip("/")
_token: tuple[str, float] | None = None


def _id_token() -> str:
    """Google-signed ID token for this agent's service account, audience = the API URL (cached)."""
    global _token
    if _token and _token[1] > time.time():
        return _token[0]
    import google.auth.transport.requests
    from google.oauth2 import id_token
    tok = id_token.fetch_id_token(google.auth.transport.requests.Request(), API)
    _token = (tok, time.time() + 45 * 60)
    return tok


def _user(tool_context: ToolContext) -> str:
    """The Gemini Enterprise user's email (Gemini Enterprise passes it to ADK agents)."""
    uid = getattr(tool_context, "user_id", "") or ""
    if "@" in uid:
        return uid
    for key in ("user_email", "email", "user:email"):
        v = tool_context.state.get(key) if tool_context.state else None
        if isinstance(v, str) and "@" in v:
            return v
    log.warning("no user email found (user_id has no @)")
    return uid


async def _call(tool_context: ToolContext, method: str, path: str, **kw) -> dict:
    headers = {"Authorization": f"Bearer {_id_token()}", "X-GE-User": _user(tool_context)}
    async with httpx.AsyncClient(base_url=API, timeout=20) as c:
        r = await c.request(method, path, headers=headers, **kw)
    if r.status_code in (401, 403):
        return {"status": "error", "say": "Is account ko Bol Khata ka access nahi hai."}
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 500 or "say" not in body and r.status_code >= 400:
        return {"status": "error", "say": body.get("say") or "Abhi khata nahi khul raha. Thodi der baad poochiye."}
    return {"status": "ok" if r.status_code < 400 else "refused", **body}


async def _resolve(tool_context: ToolContext, name_heard: str) -> tuple[str | None, dict]:
    r = await _call(tool_context, "GET", "/v1/customers/resolve", params={"name": name_heard})
    return r.get("customer_id"), r


async def get_balance(name_heard: str, tool_context: ToolContext) -> dict:
    """How much a customer owes. name_heard: the customer's name exactly as the user wrote it (e.g. "Ramesh Sharma ji")."""
    cid, r = await _resolve(tool_context, name_heard)
    if not cid:
        return {"status": r.get("status", "clarify"), "say": r.get("say")}
    b = await _call(tool_context, "GET", f"/v1/customers/{cid}/balance")
    return {"status": b["status"], "say": b.get("say")}


async def send_proof(name_heard: str, tool_context: ToolContext) -> dict:
    """Send the customer, on WhatsApp, their own voice confirmation of the latest credit entry. name_heard: the customer's name as the user wrote it."""
    cid, r = await _resolve(tool_context, name_heard)
    if not cid:
        return {"status": r.get("status", "clarify"), "say": r.get("say")}
    b = await _call(tool_context, "POST", f"/v1/customers/{cid}/proof", json={"op_id": str(uuid.uuid4())})
    return {"status": b["status"], "say": b.get("say")}


async def send_reminder(name_heard: str, tool_context: ToolContext) -> dict:
    """Send the customer a polite WhatsApp payment reminder with a UPI pay link. name_heard: the customer's name as the user wrote it."""
    cid, r = await _resolve(tool_context, name_heard)
    if not cid:
        return {"status": r.get("status", "clarify"), "say": r.get("say")}
    b = await _call(tool_context, "POST", f"/v1/customers/{cid}/reminder", json={"op_id": str(uuid.uuid4())})
    return {"status": b["status"], "say": b.get("say")}


async def daily_summary(tool_context: ToolContext) -> dict:
    """Today's totals: credit given and money collected."""
    b = await _call(tool_context, "GET", "/v1/shop/summary")
    return {"status": b["status"], "say": b.get("say")}


INSTRUCTION = """You are Bol Khata, the credit-ledger (udhaar khata) assistant of a small Indian grocery shop.
The shop owner asks in Hindi, Hinglish or English.
- Call exactly one tool for the question: get_balance, send_proof, send_reminder or daily_summary.
- name_heard: copy the customer's name exactly as the owner wrote it, with "ji"/"didi"/"sahab".
- Reply with the tool's `say` sentence exactly as given. Do not add, change or compute any number or name.
- If `say` asks which customer, ask the owner that question.
- Credit and payment entries are made by voice at the shop counter in the Bol Khata app; if asked to
  add one here, say so in one short sentence.
- For anything else not about the shop's khata, answer in one short sentence that you only handle the khata."""

root_agent = LlmAgent(
    name="bol_khata",
    model=os.environ.get("MODEL_GE", "gemini-3.5-flash-lite"),
    description="Shop credit ledger (udhaar khata): customer balances, WhatsApp proof and reminders, daily totals.",
    instruction=INSTRUCTION,
    tools=[get_balance, send_proof, send_reminder, daily_summary],
    generate_content_config=types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level="LOW"), temperature=0),
)

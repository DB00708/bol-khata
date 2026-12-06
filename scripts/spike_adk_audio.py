"""First-hour spike (Build Plan section 3): does an ADK Runner pass an inline audio part to
gemini-3.5-flash-lite and get back one typed tool call?

Uses synthetic owner clips (D13) until the real voice notes arrive. Tools here are stubs that
only record their arguments; the real tools call the ledger. Each tool sets
skip_summarization so ADK does not make a second model call after the tool.

Usage: uv run python scripts/spike_adk_audio.py
"""
from __future__ import annotations

import asyncio
import csv
import statistics
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from app.config import settings  # noqa: E402,F401  (loads .env: Vertex AI, global)
from google.adk import Agent, Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.adk.tools.tool_context import ToolContext  # noqa: E402
from google.genai import types  # noqa: E402

from scripts.seed_shop import CUSTOMERS  # noqa: E402

CALLS: list[tuple[str, dict]] = []


def _record(name: str, args: dict, tool_context: ToolContext) -> dict:
    CALLS.append((name, args))
    tool_context.actions.skip_summarization = True
    return {"status": "recorded"}


def propose_credit(customer_ref: str, item: str, amount_inr: int, confidence: float, tool_context: ToolContext) -> dict:
    """Owner gave goods on credit (udhaar). customer_ref: an id from the customer list. item: short Hindi/English word. amount_inr: whole rupees, 1-50000. confidence: 0-1."""
    return _record("propose_credit", {"customer_ref": customer_ref, "item": item, "amount_inr": amount_inr, "confidence": confidence}, tool_context)


def propose_payment(customer_ref: str, amount_inr: int, confidence: float, tool_context: ToolContext) -> dict:
    """Customer paid money back to the shop. customer_ref: an id from the customer list. amount_inr: whole rupees. confidence: 0-1."""
    return _record("propose_payment", {"customer_ref": customer_ref, "amount_inr": amount_inr, "confidence": confidence}, tool_context)


def ask_clarification(question: str, candidates: list[str], tool_context: ToolContext) -> dict:
    """Ask the owner which customer they meant when the name matches more than one customer, or is missing. candidates: customer ids."""
    return _record("ask_clarification", {"question": question, "candidates": candidates}, tool_context)


def get_balance(customer_ref: str, tool_context: ToolContext) -> dict:
    """Owner asks how much a customer owes. customer_ref: an id from the customer list."""
    return _record("get_balance", {"customer_ref": customer_ref}, tool_context)


def send_proof(customer_ref: str, entry_seq: int = 0, tool_context: ToolContext = None) -> dict:
    """Owner asks to send a customer the voice proof of an entry. entry_seq 0 = latest confirmed credit."""
    return _record("send_proof", {"customer_ref": customer_ref, "entry_seq": entry_seq}, tool_context)


def daily_summary(tool_context: ToolContext) -> dict:
    """Owner asks for today's totals."""
    return _record("daily_summary", {}, tool_context)


CUSTOMER_LIST = "\n".join(f"{cid} | {name} | {', '.join(n)}" for cid, name, _, n in CUSTOMERS)
INSTRUCTION = f"""You are the ledger assistant of a small Indian grocery shop (kirana). The owner speaks
Hindi or Hinglish into the phone. Each turn is one audio clip. Call exactly one tool for what the owner
means. Never invent a customer id: use only ids from the list. If a name matches more than one customer
(for example a surname shared by two customers), call ask_clarification with those ids. If the clip is not
about the ledger, call no tool and answer in one short Hindi sentence.

Customers (id | name | nicknames):
{CUSTOMER_LIST}
"""


def owner_rows() -> list[dict]:
    rows = list(csv.DictReader((ROOT / "eval" / "synthetic" / "owner_labels.csv").open(encoding="utf-8")))
    want = ["C01", "C08", "C15", "P01", "P05", "B01", "B03", "A01", "A03", "O01"]
    picked = []
    for sid in want:                                       # 1 clean + 1 noisy clip per line where possible
        clean = [r for r in rows if r["script_id"] == sid and r["noise"] == "none"][:1]
        noisy = [r for r in rows if r["script_id"] == sid and r["noise"] != "none"][:1]
        picked += clean + noisy
    return picked


def expected(row: dict) -> tuple[str, dict]:
    m = {"credit": "propose_credit", "payment": "propose_payment", "balance": "get_balance",
         "clarify": "ask_clarification", "out_of_scope": "(none)"}
    return m[row["intent"]], {"customer_ref": row["customer_id"], "amount_inr": row["amount_inr"]}


async def main() -> None:
    agent = Agent(
        name="bol_khata_owner", model=settings.model_owner, instruction=INSTRUCTION,
        tools=[propose_credit, propose_payment, ask_clarification, get_balance, send_proof, daily_summary],
        generate_content_config=types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(thinking_level=settings.model_owner_thinking),
            max_output_tokens=256),
    )
    sessions = InMemorySessionService()
    runner = Runner(app_name="bolkhata_spike", agent=agent, session_service=sessions)
    rows = owner_rows()
    lat, ok, results = [], 0, []
    for i, row in enumerate([rows[0]] + rows):             # first run = warm-up, not scored
        audio = (ROOT / "eval" / row["clip"]).read_bytes()
        sid = f"s_{uuid.uuid4().hex[:8]}"
        await sessions.create_session(app_name="bolkhata_spike", user_id="owner", session_id=sid,
                                      state={"shop_id": "shop_gupta"})
        msg = types.Content(role="user", parts=[types.Part.from_bytes(data=audio, mime_type="audio/ogg")])
        CALLS.clear()
        model_calls, in_tok, out_tok, text = 0, 0, 0, ""
        t0 = time.monotonic()
        async for ev in runner.run_async(user_id="owner", session_id=sid, new_message=msg):
            if ev.usage_metadata:
                model_calls += 1
                in_tok += ev.usage_metadata.prompt_token_count or 0
                out_tok += (ev.usage_metadata.candidates_token_count or 0) + (ev.usage_metadata.thoughts_token_count or 0)
            if ev.content and ev.content.parts:
                text += "".join(p.text or "" for p in ev.content.parts if getattr(p, "text", None))
        ms = int((time.monotonic() - t0) * 1000)
        if i == 0:
            print(f"warm-up {ms} ms, tool calls {CALLS}")
            continue
        want_tool, want = expected(row)
        got_tool = CALLS[0][0] if CALLS else "(none)"
        got = CALLS[0][1] if CALLS else {}
        right = got_tool == want_tool and len(CALLS) <= 1 and (
            want_tool in ("ask_clarification", "(none)")
            or (got.get("customer_ref") == want["customer_ref"]
                and (want_tool == "get_balance" or str(got.get("amount_inr")) == want["amount_inr"])))
        ok += right
        lat.append(ms)
        print(f"{'OK ' if right else 'XX '} {row['script_id']} {row['voice']:11s} {row['noise']:6s} {ms:5d} ms "
              f"calls={model_calls} tok={in_tok}/{out_tok} -> {got_tool} {got} {text[:40]!r}")
    print(f"\nADK spike: {ok}/{len(lat)} right, latency p50 {statistics.median(lat):.0f} ms, max {max(lat)} ms")


if __name__ == "__main__":
    asyncio.run(main())

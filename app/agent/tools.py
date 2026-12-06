"""ADK tools for the owner turn (Service Contracts section 2).

- shop_id comes from tool_context.state (set by the gateway), never from the model.
- Every tool sets skip_summarization (D14): the tool result ends the turn, one model call.
- Every sentence the owner hears is built by code (ledger.speech), never by the model.
- A turn executes at most one tool. A second execution is refused without any effect.
- propose_* waits for the owner clip upload before writing (D11: commit waits for both),
  and is idempotent on op_id (the ledger derives the proposal id from shop + op_id).
- The tool's outcome (the response body for the PWA) is stored on the Turn; the dict
  returned to ADK is only what the model would have seen.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from google.adk.tools.tool_context import ToolContext

from app.agent.model import TURN
from app.ledger import names, speech
from app.ledger.guard import ProposalArgs
from app.ledger.store import to_response
from app.results import Clarify, Invalid, NotFound, Ok, Unavailable

IST = timezone(timedelta(hours=5, minutes=30))


def _start(tool_context: ToolContext, name: str, args: dict[str, Any]):
    tool_context.actions.skip_summarization = True
    turn = TURN.get()
    turn.tool_runs += 1
    if turn.tool_runs > 1:
        return turn, None                         # refused: one tool per turn
    turn.tool_name, turn.tool_args = name, args
    return turn, tool_context.state["shop_id"]


def _refused() -> dict:
    return {"status": "error", "error_message": "only one tool per turn"}


def _whole_rupees(v: Any) -> Any:
    """Function-call args arrive as JSON numbers: 200.0 -> 200. Anything else is left for the guard."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


async def _propose(tool_context: ToolContext, kind: str, customer_ref: str, name_heard: str, amount_inr: Any,
                   confidence: Any, item: str = "", amount_words: str = "") -> dict:
    turn, shop_id = _start(tool_context, f"propose_{kind.lower()}",
                           {"customer_ref": customer_ref, "name_heard": name_heard, "amount_inr": amount_inr,
                            "amount_words": amount_words,
                            "item": item, "confidence": confidence})
    if shop_id is None:
        return _refused()
    clip = await turn.wait_upload()
    if isinstance(clip, BaseException):
        turn.outcome = {"error": "unavailable", "dependency": "store", "text": speech.NOT_SAVED_TEXT, "status": 503}
        return {"status": "error", "error_message": "clip not stored"}
    args = ProposalArgs(type=kind, customer_ref=customer_ref, amount_inr=_whole_rupees(amount_inr),
                        confidence=confidence, item=item or "", name_heard=name_heard or "",
                        amount_words=amount_words or None)
    r = await turn.ledger.create_proposal(shop_id, args, turn.owner_sha256, turn.op_id)
    if isinstance(r, Ok):
        turn.outcome = {**r.value, "status": 200}
        p = r.value["proposal"]
        return {"status": "awaiting_confirmation" if kind == "CREDIT" else "awaiting_owner",
                "proposal_id": p["id"], "readback_text": p["readback_text"]}
    if isinstance(r, Clarify):
        turn.outcome = {**to_response(Ok(r)), "status": 200}
        return {"status": "clarify", "question": r.question}
    if isinstance(r, Invalid):
        turn.outcome = {"kind": "answer", "error": "invalid", "field": r.field, "text": speech.RETRY_TEXT, "status": 200}
        return {"status": "error", "error_message": f"invalid {r.field}"}
    dep = r.dependency if isinstance(r, Unavailable) else type(r).__name__
    turn.outcome = {"error": "unavailable", "dependency": dep, "text": speech.NOT_SAVED_TEXT, "status": 503}
    return {"status": "error", "error_message": "store unavailable"}


async def propose_credit(customer_ref: str, name_heard: str, item: str, amount_inr: int, amount_words: str,
                         confidence: float, tool_context: ToolContext) -> dict:
    """Owner gave goods on credit (udhaar). customer_ref: an id from the customer list. name_heard: the exact words the owner used for the customer, in Latin letters (e.g. "Kumar ji"). item: short Hindi/English word. amount_inr: whole rupees, 1-10000. amount_words: the exact words the owner used for the amount, in Latin letters (e.g. "dhai sau"). confidence: 0-1."""
    return await _propose(tool_context, "CREDIT", customer_ref, name_heard, amount_inr, confidence, item, amount_words)


async def propose_payment(customer_ref: str, name_heard: str, amount_inr: int, amount_words: str, confidence: float,
                          tool_context: ToolContext) -> dict:
    """Customer paid money back to the shop. customer_ref: an id from the customer list. name_heard: the exact words the owner used for the customer, in Latin letters. amount_inr: whole rupees, 1-10000. amount_words: the exact words the owner used for the amount, in Latin letters. confidence: 0-1."""
    return await _propose(tool_context, "PAYMENT", customer_ref, name_heard, amount_inr, confidence, "", amount_words)


async def ask_clarification(question: str, candidates: list[str], tool_context: ToolContext) -> dict:
    """Ask the owner which customer they meant when the name matches more than one customer, or is missing. candidates: customer ids."""
    turn, shop_id = _start(tool_context, "ask_clarification", {"question": question, "candidates": candidates})
    if shop_id is None:
        return _refused()
    known = [c for c in (candidates or []) if c in turn.customers]          # ids outside this shop are dropped
    names = [speech.full_name(turn.customers[c]) for c in known]
    text = speech.which_customer_text(names)
    turn.outcome = {"kind": "clarify", "text": text, "candidates": known, "status": 200}
    return {"status": "clarify", "question": text}


async def get_balance(customer_ref: str, name_heard: str, tool_context: ToolContext) -> dict:
    """Owner asks how much a customer owes. customer_ref: an id from the customer list. name_heard: the exact words the owner used for the customer, in Latin letters."""
    turn, shop_id = _start(tool_context, "get_balance", {"customer_ref": customer_ref, "name_heard": name_heard})
    if shop_id is None:
        return _refused()
    who = names.resolve(name_heard or "", customer_ref, turn.customers)       # D18
    if isinstance(who, Clarify):
        turn.outcome = {"kind": "clarify", "text": who.question, "candidates": who.candidates, "status": 200}
        return {"status": "clarify", "question": who.question}
    r = await turn.ledger.balance(shop_id, customer_ref)
    if isinstance(r, Ok):
        turn.outcome = {"kind": "answer", "text": r.value["say"], "customer_id": customer_ref,
                        "balance_paise": r.value["balance_paise"], "last_entry": r.value["last_entry"], "status": 200}
        return {"status": "ok", "balance_inr": r.value["balance_paise"] // 100, "say": r.value["say"]}
    if isinstance(r, NotFound):
        turn.outcome = {"kind": "clarify", "text": speech.NAME_AGAIN_TEXT, "candidates": [], "status": 200}
        return {"status": "clarify", "question": speech.NAME_AGAIN_TEXT}
    turn.outcome = {"error": "unavailable", "dependency": "store", "text": speech.RETRY_TEXT, "status": 503}
    return {"status": "error", "error_message": "store unavailable"}


async def send_proof(customer_ref: str, name_heard: str, entry_seq: int = 0, tool_context: ToolContext = None) -> dict:
    """Owner asks to send a customer the voice proof of an entry. customer_ref: an id from the customer list. name_heard: the exact words the owner used for the customer, in Latin letters. entry_seq 0 = latest confirmed credit."""
    turn, shop_id = _start(tool_context, "send_proof", {"customer_ref": customer_ref, "name_heard": name_heard,
                                                        "entry_seq": entry_seq})
    if shop_id is None:
        return _refused()
    if turn.notifier is None:
        turn.outcome = {"kind": "answer", "text": speech.PROOF_NOT_READY_TEXT, "customer_id": customer_ref, "status": 200}
        return {"status": "error", "error_message": "proof sending not available"}
    who = names.resolve(name_heard or "", customer_ref, turn.customers)       # D18: "Sharma ji ka proof" asks
    if isinstance(who, Clarify):
        turn.outcome = {"kind": "clarify", "text": who.question, "candidates": who.candidates, "status": 200}
        return {"status": "clarify", "question": who.question}
    from app.notifier.web import proof_reply
    status, body = proof_reply(await turn.notifier.send_proof(shop_id, customer_ref, int(entry_seq or 0)))
    # A refusal (no window, no proof) is an answer to the owner, not a server error.
    turn.outcome = {"kind": "answer", "text": body["say"], "customer_id": customer_ref,
                    "proof": {k: v for k, v in body.items() if k != "say"}, "status": 200 if status < 500 else status}
    return {"status": "ok" if status == 200 else "error", "result": body.get("error") or "sent"}


async def daily_summary(tool_context: ToolContext) -> dict:
    """Owner asks for today's totals."""
    turn, shop_id = _start(tool_context, "daily_summary", {})
    if shop_id is None:
        return _refused()
    today = turn.ledger.now().astimezone(IST).date()
    credit = collected = 0
    for e in await turn.ledger.entries(shop_id):
        at = e.get("committed_at")
        if not isinstance(at, datetime) or at.astimezone(IST).date() != today:
            continue
        if e.get("type") == "CREDIT":
            credit += e.get("amount_paise", 0)
        elif e.get("type") == "PAYMENT":
            collected += e.get("amount_paise", 0)
    text = speech.daily_summary_text(credit, collected)
    turn.outcome = {"kind": "answer", "text": text, "credit_paise": credit, "collected_paise": collected, "status": 200}
    return {"status": "ok", "credit_inr": credit // 100, "collected_inr": collected // 100}


PWA_TOOLS = [propose_credit, propose_payment, ask_clarification, get_balance, send_proof, daily_summary]

"""bolkhata-api: HTTP routes (Service Contracts section 1).

Every route except /healthz needs `Authorization: Bearer <shop token>`; the shop comes from
the token, never from the request body or the model. Every response carries request_id and
(for writes) timings_ms. Errors keep the contract's shapes: 400 invalid_audio, 401, 404,
409 {error}, 429 + Retry-After, 503 {dependency}.

Notifier routes (webhook, /internal/*, /pay, /proof) live in app/notifier/web.py. After every
commit the outbox rows of that shop are processed in the background; the 5-minute sweep catches
what a throttled CPU drops. The Gemini Enterprise path (Google ID token + X-GE-User -> ge_users)
comes with the Agent Runtime step.

Run locally:  uv run uvicorn app.main:app --port 8080
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import Settings, settings as default_settings
from app.gateway import flows
from app.gateway.auth import GeAuth, ShopAuth
from app.ledger.hashing import verify_chain
from app.ledger.store import Ledger, entry_view
from app.results import NotFound, Ok

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402
log = logging.getLogger("bolkhata.api")
MAX_AUDIO_BYTES = 300 * 1024


@dataclass
class Deps:
    cfg: Settings
    ledger: Ledger
    clips: Any                # ClipStore
    verifier: Any             # Verifier
    voice: Any                # Voice
    owner: Any                # OwnerAgent
    auth: ShopAuth
    client: Any = None        # GeminiClient (warm-up, drain)
    notifier: Any = None      # app.notifier.service.Notifier
    secrets: Any = None       # async (secret name) -> value | None
    oidc: Any = None          # (authorization header) -> service account email | None
    ge: Any = None            # app.gateway.auth.GeAuth (Gemini Enterprise agent path)


def build_deps(cfg: Settings = default_settings) -> Deps:
    from google.cloud import firestore

    from app.agent.owner import OwnerAgent
    from app.clipstore.store import ClipStore, GcsBackend
    from app.llm.client import FirestoreSink
    from app.llm.runtime import get_client
    from app.verifier.verifier import Verifier
    from app.voice.voice import Voice

    from app.notifier.service import Notifier
    from app.notifier.web import google_oidc_verifier
    from app.notifier.whatsapp import WhatsApp, secret_reader

    db = firestore.AsyncClient(project=cfg.project)
    client = get_client(FirestoreSink(db))
    clips = ClipStore(GcsBackend(cfg.clips_bucket))
    secrets_ = secret_reader(cfg.project)
    from app.notifier.payproof import ScreenshotReader
    notifier = Notifier(db, WhatsApp(db, cfg, secrets=secrets_), cfg, clips=clips,
                        reader=ScreenshotReader(client, cfg))
    return Deps(cfg=cfg, ledger=Ledger(db, cfg), clips=clips,
                verifier=Verifier(client, cfg), voice=Voice(client, cfg), owner=OwnerAgent(client, cfg),
                auth=ShopAuth(db), client=client, notifier=notifier, secrets=secrets_,
                oidc=google_oidc_verifier(cfg.public_base_url, cfg.tasks_service_account),
                ge=GeAuth(db, google_oidc_verifier(cfg.public_base_url, cfg.ge_agent_service_account)))


async def warm(deps: Deps) -> None:
    """D11: warm the Gemini connection and the ADK pipeline before the first customer."""
    from app.llm.runtime import warm_up
    t = time.monotonic()
    try:
        if deps.client is not None:
            await asyncio.wait_for(warm_up(deps.client), 12)
        await asyncio.wait_for(deps.owner.warm_up(), 10)
        from app.ledger import speech
        deps.voice.prewarm([speech.RETRY_TEXT, speech.UNCLEAR_TEXT, speech.REJECTED_TEXT, speech.EXPIRED_TEXT,
                            speech.NOT_SAVED_TEXT, speech.NAME_AGAIN_TEXT, speech.OUT_OF_SCOPE_TEXT,
                            speech.CLIP_REUSED_TEXT])
    except Exception:                                    # noqa: BLE001  warm-up must never block startup
        log.exception("warm-up failed")
    import shutil
    log.info("warm-up done in %d ms; ffmpeg %s", int((time.monotonic() - t) * 1000), shutil.which("ffmpeg") or "MISSING")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if getattr(app.state, "deps", None) is None:         # tests inject their own deps
        app.state.deps = build_deps()
        await warm(app.state.deps)
    app.state.last = {}                                  # shop -> last turn/confirm usage (demo overlay)
    app.state.bg = set()                                 # background outbox tasks (keep a reference)
    yield
    if app.state.deps.client is not None:
        await app.state.deps.client.drain()


app = FastAPI(title="bolkhata-api", lifespan=lifespan)


@app.middleware("http")
async def request_id_mw(request: Request, call_next):
    request.state.request_id = f"req_{secrets.token_hex(6)}"
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


# ---------------------------------------------------------------- helpers
def deps_of(request: Request) -> Deps:
    return request.app.state.deps


async def shop_of(request: Request) -> str:
    shop = await deps_of(request).auth.shop_for(request.headers.get("authorization"))
    if shop is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    return shop


async def shop_of_or_demo(request: Request) -> str:
    """Dashboard read routes only. A shop token works as usual. With no Authorization header at all, and
    DEMO_PUBLIC_SHOP set, the caller gets that shop read-only (request.state.demo = True; private payment
    details are stripped by the route). A wrong token is still 401."""
    request.state.demo = False
    demo = deps_of(request).cfg.demo_public_shop
    if demo and not request.headers.get("authorization"):
        request.state.demo = True
        return demo
    return await shop_of(request)


_PRIVATE_FIELDS = ("payee_vpa", "payee_name", "utr_or_txn_id")


def _public_claim(c: dict) -> dict:
    """Demo view of a payment claim: no screenshot, no UPI id, payee name or UTR, no free text."""
    c = dict(c)
    c["has_image"] = False
    c.pop("text", None)
    c["fields"] = {k: ("hidden" if k in _PRIVATE_FIELDS and v else v) for k, v in (c.get("fields") or {}).items()}
    return c


async def shop_of_owner_or_ge(request: Request) -> str:
    """PWA shop token, or (only on the read + proof/reminder routes) the Gemini Enterprise agent."""
    if request.headers.get("x-ge-user") is not None:
        ge = deps_of(request).ge
        shop, status = await ge.shop_for(request.headers.get("authorization"), request.headers.get("x-ge-user")) \
            if ge else (None, 401)
        if shop is None:
            raise HTTPException(status_code=status, detail="unauthorized" if status == 401 else "forbidden")
        return shop
    return await shop_of(request)


def reply(request: Request, body: dict[str, Any], status: int | None = None) -> JSONResponse:
    body = dict(body)
    status = status or body.pop("status", 200)
    body.pop("status", None)
    body.setdefault("request_id", request.state.request_id)
    headers = {}
    if status == 429:
        headers["Retry-After"] = str(int(body.get("retry_after_s") or 2))
    return JSONResponse(body, status_code=status, headers=headers)


def check_op_id(op_id: str) -> str:
    try:
        uuid.UUID(op_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="op_id must be a UUID")
    return op_id


async def read_audio(audio: UploadFile) -> tuple[bytes, str]:
    data = await audio.read(MAX_AUDIO_BYTES + 1)
    return data, (audio.content_type or "")


def after_commit(request: Request, shop: str, body: dict) -> None:
    """Receipts and reminder scheduling right after the reply (best effort; the sweep is the backstop)."""
    notifier = deps_of(request).notifier
    if notifier is None or body.get("outcome") != "committed":
        return
    task = asyncio.create_task(notifier.sweep(shop_id=shop))
    request.app.state.bg.add(task)
    task.add_done_callback(request.app.state.bg.discard)


def remember(request: Request, shop: str, kind: str, body: dict, tap: list[dict]) -> None:
    hops = [{"name": k, "ms": v} for k, v in (body.get("timings_ms") or {}).items()]
    calls = [{"model": r.get("model"), "op": r.get("op"), "hedge": r.get("hedge"), "result": r.get("result"),
              "latency_ms": r.get("latency_ms"), "sent_after_ms": r.get("sent_after_ms"),
              "tokens": (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0) + (r.get("thinking_tokens") or 0),
              "cost_usd": r.get("cost_usd")} for r in tap]
    request.app.state.last[shop] = {"kind": kind, "request_id": request.state.request_id, "hops": hops,
                                    "calls": calls, "tts": body.get("tts"), "tts_reason": body.get("tts_reason")}


# ---------------------------------------------------------------- routes
@app.get("/health")
@app.get("/healthz")            # note: run.app's front end reserves /healthz; use /health there
async def healthz():
    return {"ok": True}


@app.post("/v1/turns")
async def post_turn(request: Request, audio: UploadFile = File(...), op_id: str = Form(...),
                    shop: str = Depends(shop_of)):
    check_op_id(op_id)
    d = deps_of(request)
    data, mime = await read_audio(audio)
    tap: list[dict] = []
    body = await flows.owner_turn(
        flows.TurnDeps(d.ledger, d.clips, d.owner, d.voice, d.cfg.deadline_propose_ms / 1000, d.notifier),
        shop, op_id, data, mime, request.state.request_id, tap=tap)
    remember(request, shop, "turn", body, tap)
    return reply(request, body)


@app.post("/v1/proposals/{proposal_id}/confirm")
async def post_confirm(request: Request, proposal_id: str, audio: UploadFile = File(...), op_id: str = Form(...),
                       shop: str = Depends(shop_of)):
    check_op_id(op_id)
    d = deps_of(request)
    data, mime = await read_audio(audio)
    tap: list[dict] = []
    body = await flows.confirm_credit(
        flows.ConfirmDeps(d.ledger, d.clips, d.verifier, d.voice, d.cfg.deadline_confirm_ms / 1000),
        shop, proposal_id, op_id, data, mime, request.state.request_id, tap=tap)
    remember(request, shop, "confirm", body, tap)
    after_commit(request, shop, body)
    return reply(request, body)


class OpBody(BaseModel):
    op_id: str


class DecisionBody(BaseModel):
    op_id: str
    yes: bool


@app.post("/v1/proposals/{proposal_id}/save-unconfirmed")
async def post_save_unconfirmed(request: Request, proposal_id: str, b: OpBody, shop: str = Depends(shop_of)):
    d = deps_of(request)
    body = await flows.owner_decision(d.ledger, d.voice, shop, proposal_id, check_op_id(b.op_id), "unconfirmed",
                                      request_id=request.state.request_id)
    after_commit(request, shop, body)
    return reply(request, body)


@app.post("/v1/proposals/{proposal_id}/owner-decision")
async def post_owner_decision(request: Request, proposal_id: str, b: DecisionBody, shop: str = Depends(shop_of)):
    d = deps_of(request)
    body = await flows.owner_decision(d.ledger, d.voice, shop, proposal_id, check_op_id(b.op_id), "payment",
                                      yes=b.yes, request_id=request.state.request_id)
    after_commit(request, shop, body)
    return reply(request, body)


@app.get("/v1/disputes")
async def get_disputes(request: Request, shop: str = Depends(shop_of)):
    d = deps_of(request)
    return [] if d.notifier is None else await d.notifier.escalated(shop)


@app.post("/v1/disputes/{seq}/decision")
async def post_dispute_decision(request: Request, seq: int, b: DecisionBody, shop: str = Depends(shop_of)):
    """Owner card on an ESCALATED entry: yes = [Entry sahi hai], no = [Entry galat thi] (reversal)."""
    d = deps_of(request)
    if d.notifier is None:
        raise HTTPException(503, "notifier")
    return reply(request, await d.notifier.owner_decides(d.ledger, shop, seq, b.yes))


@app.get("/v1/alerts")
async def get_alerts(request: Request, shop: str = Depends(shop_of)):
    """Owner cards for customer messages nothing else answered, or that failed to process."""
    d = deps_of(request)
    return [] if d.notifier is None else await d.notifier.alerts(shop)


@app.post("/v1/alerts/{alert_id}/dismiss")
async def post_alert_dismiss(request: Request, alert_id: str, b: OpBody, shop: str = Depends(shop_of)):
    d = deps_of(request)
    if d.notifier is None:
        raise HTTPException(503, "notifier")
    return reply(request, await d.notifier.dismiss_alert(shop, alert_id))


@app.get("/v1/payments")
async def get_payments(request: Request, shop: str = Depends(shop_of_or_demo)):
    """Owner payment cards (flow.md section 8): verified (Undo) and check (Accept / Reject)."""
    d = deps_of(request)
    cards = [] if d.notifier is None else await d.notifier.payment_cards(shop)
    return [_public_claim(c) for c in cards] if request.state.demo else cards


@app.get("/v1/config")
async def get_config(request: Request, shop: str = Depends(shop_of_or_demo)):
    """Client knobs (owner app and dashboard): poll interval and who verifies payments."""
    cfg = deps_of(request).cfg
    owner, shop_name = cfg.owner_name, ""
    try:
        s = await deps_of(request).ledger.shop_ref(shop).get()
        doc = (s.to_dict() or {}) if s.exists else {}
        owner = doc.get("owner_name") or owner
        shop_name = doc.get("name") or ""
    except Exception:                                    # noqa: BLE001
        pass
    return reply(request, {"pwa_poll_ms": cfg.pwa_poll_ms, "owner_name": owner, "shop_name": shop_name,
                           "auto_accept_payments": cfg.auto_accept_payments, "demo": bool(request.state.demo)})


@app.get("/v1/dashboard")
async def get_dashboard(request: Request, shop: str = Depends(shop_of_or_demo)):
    """Owner dashboard summary: every customer with total, payable, disputed, pending, last payment."""
    from app.ledger import speech
    d = deps_of(request)
    try:
        customers = await d.ledger.customers(shop)
        entries = await d.ledger.entries(shop)
    except Exception:                                    # noqa: BLE001
        return reply(request, {"error": "unavailable", "dependency": "store"}, 503)
    last_pay: dict[str, Any] = {}
    paid: dict[str, int] = {}
    for e in entries:
        if e.get("type") == "PAYMENT":
            cid = e.get("customer_id")
            paid[cid] = paid.get(cid, 0) + int(e.get("amount_paise", 0))
            at = e.get("committed_at")
            if at and (cid not in last_pay or at > last_pay[cid]):
                last_pay[cid] = at
    rows = []
    for cid, c in customers.items():
        r = {"id": cid, "name": speech.full_name(c), "balance_paise": c.get("balance_paise", 0),
             "paid_paise": paid.get(cid, 0),
             "last_payment_at": last_pay[cid].isoformat() if cid in last_pay else None}
        if d.notifier is not None:
            try:
                due = await d.notifier.due(shop, cid)
                r.update({"payable_paise": due.payable, "disputed_paise": due.disputed,
                          "pending_paise": sum(x["amount_paise"] for x in due.pending)})
            except Exception:                            # noqa: BLE001
                log.exception("due failed")
        rows.append(r)
    cards = [] if d.notifier is None else await d.notifier.payment_cards(shop)
    return reply(request, {
        "customers": sorted(rows, key=lambda r: r["name"].lower()),
        "total_paise": sum(r["balance_paise"] for r in rows),
        "payable_paise": sum(max(r.get("payable_paise", r["balance_paise"]), 0) for r in rows),
        "to_verify": sum(1 for c in cards if c["state"] == "REVIEW")})


@app.get("/v1/customers/{customer_id}/timeline")
async def get_timeline(request: Request, customer_id: str, shop: str = Depends(shop_of_or_demo)):
    d = deps_of(request)
    if d.notifier is None:
        return reply(request, {"error": "unavailable", "dependency": "notifier"}, 503)
    if not (await d.ledger.customer_ref(shop, customer_id).get()).exists:
        return reply(request, {"error": "not_found"}, 404)
    t = await d.notifier.timeline(shop, customer_id)
    if request.state.demo:
        t["claims"] = [_public_claim(c) for c in t["claims"]]
        t["entries"] = [dict(e, claim_id=None) for e in t["entries"]]
    return reply(request, t)


@app.get("/v1/payments/{check_id}/image")
async def get_payment_image(request: Request, check_id: str, shop: str = Depends(shop_of)):
    d = deps_of(request)
    r = None if d.notifier is None else await d.notifier.payment_image(shop, check_id)
    if r is None:
        raise HTTPException(404, "image")
    return Response(r[0], media_type=r[1], headers={"Cache-Control": "private, max-age=300"})


@app.post("/v1/payments/{check_id}/decision")
async def post_payment_decision(request: Request, check_id: str, b: DecisionBody, shop: str = Depends(shop_of)):
    """REVIEW card: yes = Accept, no = Reject. AUTO_ACCEPTED card: no = Undo, yes = keep."""
    d = deps_of(request)
    if d.notifier is None:
        raise HTTPException(503, "notifier")
    return reply(request, await d.notifier.decide_payment(shop, check_id, b.yes))


@app.get("/v1/customers")
async def get_customers(request: Request, shop: str = Depends(shop_of)):
    from app.ledger import speech
    try:
        customers = await deps_of(request).ledger.customers(shop)
    except Exception:                                    # noqa: BLE001
        return reply(request, {"error": "unavailable", "dependency": "store"}, 503)
    rows = [{"id": cid, "name": speech.full_name(c), "nicknames": c.get("nicknames") or [],
             "balance_paise": c.get("balance_paise", 0)} for cid, c in customers.items()]
    n = deps_of(request).notifier
    if n is not None:
        for r in rows:
            try:
                due = await n.due(shop, r["id"])
                r.update({"payable_paise": due.payable, "disputed_paise": due.disputed,
                          "pending_paise": sum(x["amount_paise"] for x in due.pending), "total_paise": due.total})
            except Exception:                            # noqa: BLE001  the list still shows the balance
                log.exception("due failed")
    return JSONResponse(sorted(rows, key=lambda r: r["name"].lower()),
                        headers={"X-Request-Id": request.state.request_id})


@app.get("/v1/customers/resolve")
async def get_resolve(request: Request, name: str = "", shop: str = Depends(shop_of_owner_or_ge)):
    """D18 name check for a typed or spoken name (Gemini Enterprise path): one match or a question."""
    from app.ledger import names, speech
    try:
        customers = await deps_of(request).ledger.customers(shop)
    except Exception:                                    # noqa: BLE001  never a 500 on a store outage
        return reply(request, {"error": "unavailable", "dependency": "store"}, 503)
    ids = names.matching_ids(name, customers)
    if len(ids) == 1:
        return reply(request, {"customer_id": ids[0], "name": speech.full_name(customers[ids[0]])})
    return reply(request, {"customer_id": None, "candidates": [speech.full_name(customers[i]) for i in ids],
                           "say": speech.which_customer_text([speech.full_name(customers[i]) for i in ids])})


@app.post("/v1/customers/{customer_id}/reminder")
async def post_reminder(request: Request, customer_id: str, b: OpBody, shop: str = Depends(shop_of_owner_or_ge)):
    """send_reminder tool: the udhaar_reminder_hi template with a /pay link (one per customer per day)."""
    from app.notifier.web import reminder_reply
    check_op_id(b.op_id)
    notifier = deps_of(request).notifier
    if notifier is None:
        return reply(request, {"error": "unavailable", "dependency": "notifier"}, 503)
    status, body = reminder_reply(await notifier.send_reminder(shop, customer_id, manual=True))
    return reply(request, body, status)


@app.get("/v1/shop/summary")
async def get_summary(request: Request, shop: str = Depends(shop_of_owner_or_ge)):
    """daily_summary tool: today's credit and collections (IST), sentence built by code."""
    from datetime import timedelta, timezone
    from app.ledger import speech
    ist = timezone(timedelta(hours=5, minutes=30))
    lg = deps_of(request).ledger
    today = lg.now().astimezone(ist).date()
    credit = collected = 0
    for e in await lg.entries(shop):
        at = e.get("committed_at")
        if at is None or at.astimezone(ist).date() != today:
            continue
        if e.get("type") == "CREDIT":
            credit += e.get("amount_paise", 0)
        elif e.get("type") == "PAYMENT":
            collected += e.get("amount_paise", 0)
    return reply(request, {"credit_paise": credit, "collected_paise": collected,
                           "say": speech.daily_summary_text(credit, collected)})


@app.get("/v1/customers/{customer_id}/balance")
async def get_balance(request: Request, customer_id: str, shop: str = Depends(shop_of_owner_or_ge)):
    r = await deps_of(request).ledger.balance(shop, customer_id)
    if isinstance(r, Ok):
        return reply(request, r.value)
    if isinstance(r, NotFound):
        return reply(request, {"error": "not_found"}, 404)
    return reply(request, {"error": "unavailable", "dependency": "store"}, 503)   # never 0 on an error


@app.get("/v1/customers/{customer_id}/entries")
async def get_entries(request: Request, customer_id: str, limit: int = 20, shop: str = Depends(shop_of)):
    lg = deps_of(request).ledger
    try:
        if not (await lg.customer_ref(shop, customer_id).get()).exists:
            return reply(request, {"error": "not_found"}, 404)
        # Demo scale: filter in code, so no composite index is needed.
        rows = [entry_view(e) for e in await lg.entries(shop) if e.get("customer_id") == customer_id]
        states = {}
        async for r in lg.shop_ref(shop).collection("receipts").where(
                filter=FieldFilter("customer_id", "==", customer_id)).stream():
            states[int(r.to_dict()["seq"])] = r.to_dict().get("state")
        for e in rows:
            e["receipt_state"] = states.get(e["seq"])
    except Exception:                                    # noqa: BLE001
        return reply(request, {"error": "unavailable", "dependency": "store"}, 503)
    rows.sort(key=lambda e: e["seq"], reverse=True)
    return JSONResponse(rows[:max(1, min(limit, 100))], headers={"X-Request-Id": request.state.request_id})


class ProofBody(BaseModel):
    op_id: str
    seq: int = 0


@app.post("/v1/customers/{customer_id}/proof")
async def post_proof(request: Request, customer_id: str, b: ProofBody, shop: str = Depends(shop_of_owner_or_ge)):
    from app.notifier.web import proof_reply
    check_op_id(b.op_id)
    notifier = deps_of(request).notifier
    if notifier is None:
        return reply(request, {"error": "unavailable", "dependency": "notifier"}, 503)
    status, body = proof_reply(await notifier.send_proof(shop, customer_id, b.seq))
    return reply(request, body, status)


@app.get("/v1/clips/{sha256}")
async def get_clip(request: Request, sha256: str, format: str = "", shop: str = Depends(shop_of)):
    """302 to a signed URL (contract). ?format=json returns {url} instead (additive): a browser
    fetch with an Authorization header can't follow a cross-origin redirect, so the PWA sets
    <audio src> to the signed URL itself."""
    url = await deps_of(request).clips.signed_url(shop, sha256)
    if not url:
        return reply(request, {"error": "not_found"}, 404)
    if format == "json":
        return reply(request, {"url": url})
    return RedirectResponse(url, status_code=302)


@app.get("/v1/audio/{audio_id}")
async def get_audio(request: Request, audio_id: str, shop: str = Depends(shop_of)):
    hit = deps_of(request).voice.cache.get(audio_id)
    if hit is None:
        return reply(request, {"error": "not_found"}, 404)
    data, mime = hit
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


@app.get("/v1/shop/verify-chain")
async def get_verify_chain(request: Request, shop: str = Depends(shop_of)):
    try:
        entries = await deps_of(request).ledger.entries(shop)
    except Exception:                                    # noqa: BLE001
        return reply(request, {"error": "unavailable", "dependency": "store"}, 503)
    ok, n, bad = verify_chain(entries)
    body: dict[str, Any] = {"ok": ok, "entries": n}
    if bad is not None:
        body["first_bad_seq"] = bad
    return reply(request, body)


class RunLogBody(BaseModel):
    """One step of a device test run (PWA -> Firestore shops/{shop}/runlog). Timings and labels only, no audio."""
    run_id: str = Field(max_length=40)
    step: str = Field(max_length=40)                     # turn | confirm | save | decide | error
    status: int = 0
    outcome: str | None = Field(default=None, max_length=40)
    kind: str | None = Field(default=None, max_length=40)
    text: str | None = Field(default=None, max_length=300)
    capture_ms: int | None = None
    client_ms: int | None = None
    timings_ms: dict[str, int] = Field(default_factory=dict)
    cost_inr: float | None = None
    tts: str | None = Field(default=None, max_length=40)
    net: str | None = Field(default=None, max_length=20)  # navigator.connection.effectiveType
    device: str | None = Field(default=None, max_length=80)


@app.post("/v1/runlog")
async def post_runlog(request: Request, b: RunLogBody, shop: str = Depends(shop_of)):
    if len(b.timings_ms) > 20:
        raise HTTPException(status_code=400, detail="too many timings")
    from google.cloud import firestore as fs
    row = b.model_dump() | {"shop_id": shop, "request_id": request.state.request_id, "at": fs.SERVER_TIMESTAMP}
    try:
        await deps_of(request).auth.db.collection("shops").document(shop).collection("runlog").add(row)
    except Exception:                                    # noqa: BLE001  logging must never break the demo
        log.warning("runlog write failed")
        return reply(request, {"saved": False}, 503)
    return reply(request, {"saved": True})


@app.get("/v1/usage/last-turn")
async def get_last_turn(request: Request, shop: str = Depends(shop_of)):
    return reply(request, request.app.state.last.get(shop) or {"hops": [], "calls": []})


from app.notifier.web import router as notifier_router  # noqa: E402

app.include_router(notifier_router)

# ---------------------------------------------------------------- PWA (D20: served by this service)
_PWA = Path(__file__).resolve().parent.parent / "pwa"
if _PWA.is_dir():
    app.mount("/", StaticFiles(directory=_PWA, html=True), name="pwa")

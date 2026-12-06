"""Notifier routes: WhatsApp webhook, Cloud Tasks / Scheduler targets, public /pay and /proof.

- GET  /webhooks/whatsapp   Meta's verification handshake: hub.verify_token must equal the
                            `wa-verify-token` secret; the reply is hub.challenge.
- POST /webhooks/whatsapp   X-Hub-Signature-256 = "sha256=" + HMAC-SHA256(raw body, app secret);
                            a bad or missing signature -> 401, nothing is read.
- POST /internal/tasks/reminder, /internal/cron/outbox-sweep: a Google-signed OIDC ID token for the
  runtime service account (Cloud Tasks and Cloud Scheduler send one); anything else -> 401.
- GET /pay/{token}   302 to upi://pay (Contracts section 1); expired or unknown -> 404.
- GET /proof/{token} a small page: the customer's own confirmation clip (signed URL) and the hash.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
from datetime import timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from app.ledger import speech
from app.results import Duplicate, NotFound, Ok, RateLimited, Refused

log = logging.getLogger("bolkhata.notifier")
IST = timezone(timedelta(hours=5, minutes=30))
router = APIRouter()


def signature_ok(body: bytes, header: str | None, app_secret: str | None) -> bool:
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    want = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header[len("sha256="):])


def google_oidc_verifier(audience: str, allowed_email: str):
    """Returns verify(bearer) -> email | None. google-auth checks the signature, expiry and audience."""
    def verify(authorization: str | None) -> str | None:
        if not authorization or not authorization.startswith("Bearer ") or not audience or not allowed_email:
            return None
        from google.auth.transport import requests as greq
        from google.oauth2 import id_token
        try:
            claims = id_token.verify_oauth2_token(authorization[7:], greq.Request(), audience)
        except Exception:                                   # noqa: BLE001  any failure = not authorized
            return None
        if claims.get("email") != allowed_email or not claims.get("email_verified"):
            return None
        return claims["email"]
    return verify


def proof_reply(r) -> tuple[int, dict]:
    """Notifier result -> (HTTP status, body) for the proof route and the send_proof tool."""
    if isinstance(r, (Ok, Duplicate)):
        wamid = r.value.wamid if isinstance(r, Ok) and r.value else getattr(r, "saved", None)
        return 200, {"wamid": wamid, "say": speech.PROOF_SENT_TEXT}
    if isinstance(r, NotFound):
        return 404, {"error": "not_found", "what": r.what, "say": speech.NAME_AGAIN_TEXT if r.what == "customer"
                     else speech.PROOF_NO_PROOF_TEXT}
    if isinstance(r, Refused):
        say = {"no_window": speech.PROOF_NO_WINDOW_TEXT, "no_proof": speech.PROOF_NO_PROOF_TEXT,
               "no_phone": speech.PROOF_NO_PHONE_TEXT, "no_opt_in": speech.PROOF_NO_PHONE_TEXT}.get(
                   r.reason, speech.NOT_SAVED_TEXT)
        return 409, {"error": r.reason, "say": say}
    if isinstance(r, RateLimited):
        return 429, {"error": "rate_limited", "retry_after_s": r.retry_after_s or 30, "say": speech.RETRY_TEXT}
    return 503, {"error": "unavailable", "dependency": "whatsapp", "say": speech.RETRY_TEXT}


def reminder_reply(r) -> tuple[int, dict]:
    """Notifier result -> (HTTP status, body) for the reminder route and the send_reminder tool."""
    if isinstance(r, (Ok, Duplicate)):
        return 200, {"sent": True, "say": speech.REMINDER_SENT_TEXT}
    if isinstance(r, NotFound):
        return 404, {"error": "not_found", "say": speech.NAME_AGAIN_TEXT}
    if isinstance(r, Refused):
        say = {"nothing_due": speech.REMINDER_NOTHING_DUE_TEXT, "no_phone": speech.PROOF_NO_PHONE_TEXT,
               "no_opt_in": speech.PROOF_NO_PHONE_TEXT}.get(r.reason, speech.NOT_SAVED_TEXT)
        return 409, {"error": r.reason, "say": say}
    if isinstance(r, RateLimited):
        return 429, {"error": "rate_limited", "retry_after_s": r.retry_after_s or 30, "say": speech.RETRY_TEXT}
    return 503, {"error": "unavailable", "dependency": "whatsapp", "say": speech.RETRY_TEXT}


def _deps(request: Request):
    return request.app.state.deps


def _internal_ok(request: Request) -> bool:
    verify = getattr(_deps(request), "oidc", None)
    return bool(verify and verify(request.headers.get("authorization")))


# ---------------------------------------------------------------- webhook
@router.get("/webhooks/whatsapp")
async def wa_verify(request: Request):
    q = request.query_params
    want = await _deps(request).secrets(_deps(request).cfg.secret_wa_verify_token)
    if q.get("hub.mode") == "subscribe" and want and hmac.compare_digest(q.get("hub.verify_token", ""), want):
        return PlainTextResponse(q.get("hub.challenge", ""))
    return PlainTextResponse("forbidden", status_code=403)


@router.post("/webhooks/whatsapp")
async def wa_webhook(request: Request):
    d = _deps(request)
    body = await request.body()
    secret = await d.secrets(d.cfg.secret_wa_app_secret)
    if not signature_ok(body, request.headers.get("x-hub-signature-256"), secret):
        log.warning("webhook signature rejected")
        return PlainTextResponse("unauthorized", status_code=401)
    import json
    try:
        payload = json.loads(body)
    except ValueError:
        return PlainTextResponse("bad json", status_code=400)
    counts = await d.notifier.handle_webhook(payload)
    log.info("webhook %s", counts)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- Cloud Tasks / Scheduler
@router.post("/internal/tasks/reminder")
async def task_reminder(request: Request):
    if not _internal_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    try:
        b = await request.json()
        shop_id, cus, due = str(b["shop_id"]), str(b["customer_id"]), str(b.get("due_date", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return JSONResponse({"error": "bad_body"}, status_code=400)    # 4xx: Cloud Tasks stops, no retry loop
    r = await _deps(request).notifier.send_reminder(shop_id, cus, due)
    # 2xx tells Cloud Tasks to stop; only a retryable failure returns 5xx so the queue retries it.
    if isinstance(r, (Ok, Duplicate, Refused, NotFound)):
        return JSONResponse({"result": type(r).__name__, "reason": getattr(r, "reason", None)})
    return JSONResponse({"result": type(r).__name__}, status_code=503)


@router.post("/internal/tasks/screenshot-ask")
async def task_screenshot_ask(request: Request):
    """flow.md B2: 90 s after the Pay link opened, ask for the UPI screenshot (once per link)."""
    if not _internal_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    try:
        b = await request.json()
        shop_id, cus, tok = str(b["shop_id"]), str(b["customer_id"]), str(b["token"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return JSONResponse({"error": "bad_body"}, status_code=400)
    r = await _deps(request).notifier.screenshot_ask(shop_id, cus, tok)
    if isinstance(r, (Ok, Duplicate, Refused, NotFound)):
        return JSONResponse({"result": type(r).__name__, "reason": getattr(r, "reason", None)})
    return JSONResponse({"result": type(r).__name__}, status_code=503)


@router.post("/internal/tasks/pay-nudge")
async def task_pay_nudge(request: Request):
    """Screenshot nudge after a Pay link open: +2 h and the next day (cancelled by a screenshot or payment)."""
    if not _internal_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    try:
        b = await request.json()
        shop_id, cus, tok, n = str(b["shop_id"]), str(b["customer_id"]), str(b["token"]), int(b["n"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return JSONResponse({"error": "bad_body"}, status_code=400)
    r = await _deps(request).notifier.pay_nudge(shop_id, cus, tok, n)
    if isinstance(r, (Ok, Duplicate, Refused, NotFound)):
        return JSONResponse({"result": type(r).__name__, "reason": getattr(r, "reason", None)})
    return JSONResponse({"result": type(r).__name__}, status_code=503)


@router.post("/internal/cron/outbox-sweep")
async def cron_sweep(request: Request):
    """Cloud Scheduler, every 5 min: the outbox, then any inbound message stuck FAILED / PROCESSING."""
    if not _internal_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    n = _deps(request).notifier
    out = await n.sweep()
    try:
        out.update({f"inbound_{k}": v for k, v in (await n.sweep_inbound()).items()})
    except Exception:                                  # noqa: BLE001  the outbox result still counts
        log.exception("inbound sweep failed")
    return JSONResponse(out)


# ---------------------------------------------------------------- public pages
def _amount(paise: int) -> str:
    return str(paise // 100) if paise % 100 == 0 else f"{paise / 100:.2f}"


@router.get("/pay/{token}")
async def pay(request: Request, token: str):
    d = _deps(request)
    t = await d.notifier.read_token("pay", token)
    if t is None:
        return HTMLResponse("<h1>Link expired</h1>", status_code=404)
    shop = (await d.notifier.shop(t["shop_id"]).get()).to_dict() or {}
    vpa = shop.get("vpa") or d.cfg.upi_vpa
    if not vpa:
        return HTMLResponse("<h1>UPI not set up</h1>", status_code=404)
    name = shop.get("name") or d.cfg.upi_payee_name
    try:
        await d.notifier.pay_opened(token, t)          # flow.md B1: screenshot request 90 s later
    except Exception:                                  # noqa: BLE001  the customer must still reach the UPI app
        log.exception("pay_opened failed")
    url = (f"upi://pay?pa={quote(vpa, safe='@.')}&pn={quote(name)}&am={_amount(int(t['amount_paise']))}"
           f"&cu=INR&tn=BolKhata")
    return RedirectResponse(url, status_code=302)


@router.get("/proof/{token}")
async def proof_page(request: Request, token: str):
    d = _deps(request)
    t = await d.notifier.read_token("proof", token)
    if t is None:
        return HTMLResponse("<h1>Link expired</h1>", status_code=404)
    snap = await d.notifier.shop(t["shop_id"]).collection("entries").document(f"{int(t['seq']):08d}").get()
    if not snap.exists:
        return HTMLResponse("<h1>Not found</h1>", status_code=404)
    e = snap.to_dict()
    url = await d.clips.signed_url(t["shop_id"], e["customer_clip_sha256"], 600) if e.get("customer_clip_sha256") else None
    when = e["committed_at"].astimezone(IST)
    esc = html.escape
    audio = f'<audio controls preload="none" src="{esc(url)}"></audio>' if url else "<p>Recording not available.</p>"
    page = f"""<!doctype html><html lang="hi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bol Khata proof</title>
<style>body{{font-family:system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;line-height:1.5}}
code{{word-break:break-all;background:#f3f3f3;padding:.1rem .3rem}}</style></head><body>
<h1>Aapki awaaz mein confirm</h1>
<p>{when.day} {when:%b %Y}, {when:%H:%M} IST<br><strong>{esc(speech.inr(e['amount_paise']))}</strong> {esc(e.get('item') or '')}</p>
{audio}
<p>Entry #{int(e['seq'])} hash:<br><code>{esc(e['entry_hash'])}</code></p>
<p>Galat ho to WhatsApp par NAHI likhein.</p></body></html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

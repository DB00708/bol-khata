"""Notifier with a fake WhatsApp transport: no real message is ever sent from these tests."""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import secrets
import shutil
import subprocess
import uuid
from datetime import timedelta

import httpx
import pytest

from app.clipstore.store import ClipStore, MemoryBackend
from app.config import Settings
from app.gateway.auth import GeAuth, ShopAuth
from app.ledger.store import Ledger
from app.main import Deps, app
from app.notifier.service import IST, Notifier, task_id
from app.notifier.whatsapp import WhatsApp
from app.results import Duplicate, Ok, Refused

CFG = dataclasses.replace(Settings(), wa_send_enabled=True, public_base_url="https://api.test",
                          wa_phone_number_id="PNID", tasks_service_account="sa@test")
APP_SECRET, VERIFY = "app-secret-test", "verify-test"
SECRETS = {CFG.secret_wa_token: "tok-test", CFG.secret_wa_app_secret: APP_SECRET, CFG.secret_wa_verify_token: VERIFY}


class FakeMeta:
    """Records every call; replies from a script (default: success with a new wamid)."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.script: list = []

    async def __call__(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if self.script:
            r = self.script.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        if url.endswith("/media"):
            return httpx.Response(200, json={"id": f"media_{len(self.calls)}"})
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{uuid.uuid4().hex[:10]}"}]})

    def sent(self, kind=None):
        out = [k["json"] for _, u, k in self.calls if u.endswith("/messages")]
        return [b for b in out if kind is None or b["type"] == kind]


class FakeTasks:
    def __init__(self):
        self.tasks: dict[str, tuple] = {}

    async def enqueue(self, name, url, body, when):
        if name in self.tasks:
            return "exists"
        self.tasks[name] = (url, json.loads(body), when)
        return "created"


async def secrets_fake(name):
    return SECRETS.get(name)


@pytest.fixture
def phone():
    return f"+9199{uuid.uuid4().int % 10**8:08d}"


def cfg_for(phone, **kw):
    """Test config whose recipient allowlist holds only this test's phone."""
    return dataclasses.replace(CFG, wa_recipient_allowlist=(phone,), **kw)


@pytest.fixture
def env(db, shop, clock, phone):
    meta, tasks, clips = FakeMeta(), FakeTasks(), ClipStore(MemoryBackend())
    cfg = cfg_for(phone)
    wa = WhatsApp(db, cfg, transport=meta, secrets=secrets_fake, now=clock)
    n = Notifier(db, wa, cfg, enqueuer=tasks, now=clock, clips=clips)
    return n, meta, tasks, clips


async def give_phone(db, shop, phone, cus="cus_ramesh_sharma", opt_in=True, balance=20000):
    await db.collection("shops").document(shop).collection("customers").document(cus).set(
        {"phone_e164": phone, "reminder_opt_in": opt_in, "balance_paise": balance}, merge=True)
    await db.collection("phones").document(phone).set({"shop_id": shop, "customer_id": cus})


async def add_entry(db, shop, clock, seq=1, cus="cus_ramesh_sharma", proof="CONFIRMED", clip_sha=None, typ="CREDIT"):
    e = {"shop_id": shop, "seq": seq, "type": typ, "customer_id": cus, "item": "aata", "amount_paise": 20000,
         "proof_status": proof, "customer_clip_sha256": clip_sha, "entry_hash": hashlib.sha256(f"{shop}{seq}".encode()).hexdigest(),
         "committed_at": clock(), "dispute_status": "NONE"}
    await db.collection("shops").document(shop).collection("entries").document(f"{seq:08d}").set(e)
    await db.collection("outbox").document(f"obx_rcpt_{shop}_{seq}").set(
        {"kind": "SEND_RECEIPT", "payload": {"shop_id": shop, "seq": seq}, "state": "PENDING", "attempts": 0})
    return e


async def outbox_state(db, shop, seq=1):
    return (await db.collection("outbox").document(f"obx_rcpt_{shop}_{seq}").get()).to_dict()


# ---------------------------------------------------------------- receipts
async def test_receipt_template_once(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    e = await add_entry(db, shop, clock)
    assert (await n.sweep(shop_id=shop)) == {"DONE": 1}
    [body] = meta.sent("template")
    assert body["to"] == phone and body["template"]["name"] == CFG.wa_template_receipt
    params = [p["text"] for p in body["template"]["components"][0]["parameters"]]
    shop_name = (await db.collection("shops").document(shop).get()).to_dict()["name"]
    assert params == ["Ramesh Sharma", shop_name, "200", "aata udhaar", "200", e["entry_hash"][:12]]
    # The params fill the APPROVED template body (copied from Meta, 6 Dec) in the right order.
    approved = ("Namaste {{1}} ji, {{2}} mein ₹{{3}} {{4}} likha gaya. Kul baaki ₹{{5}}. Hash {{6}}. "
                "Galat ho to NAHI likhein.")
    text = approved
    for i, p in enumerate(params, 1):
        text = text.replace("{{%d}}" % i, p)
    assert text == (f"Namaste Ramesh Sharma ji, {shop_name} mein ₹200 aata udhaar likha gaya. Kul baaki ₹200. "
                    f"Hash {e['entry_hash'][:12]}. Galat ho to NAHI likhein.")
    assert meta.calls[0][2]["headers"]["Authorization"] == "Bearer tok-test"
    # A second sweep and a direct resend never reach Meta again.
    assert (await n.sweep(shop_id=shop)) == {}
    assert isinstance(await n.send_receipt(shop, 1), Duplicate)
    assert len(meta.calls) == 1


async def test_receipt_free_text_inside_window(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() + timedelta(hours=3)}, merge=True)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    [body] = meta.sent()
    assert body["type"] == "interactive" and body["interactive"]["type"] == "button"
    assert "₹200 aata udhaar" in body["interactive"]["body"]["text"]
    assert [b["reply"] for b in body["interactive"]["action"]["buttons"]] == [
        {"id": "ack:1", "title": "Sahi hai"}, {"id": "dis:1", "title": "Galat hai"}]


async def test_no_phone_or_no_opt_in_sends_nothing(env, db, shop, clock, phone):
    n, meta, *_ = env
    await add_entry(db, shop, clock, seq=1, cus="cus_raju")                 # no phone
    await give_phone(db, shop, phone, cus="cus_verma", opt_in=False)
    await add_entry(db, shop, clock, seq=2, cus="cus_verma")                # phone, no opt-in
    assert (await n.sweep(shop_id=shop)) == {"SKIPPED": 2}
    assert meta.calls == []


async def test_master_switch_off_sends_nothing(db, shop, clock, phone):
    meta = FakeMeta()
    off = cfg_for(phone, wa_send_enabled=False)
    n = Notifier(db, WhatsApp(db, off, transport=meta, secrets=secrets_fake, now=clock), off,
                 enqueuer=FakeTasks(), now=clock)
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    assert (await n.sweep(shop_id=shop)) == {"SKIPPED": 1}
    assert meta.calls == []


async def test_recipient_not_on_allowlist_is_refused(env, db, shop, clock, phone):
    """Only allowlisted numbers get anything: text, template, voice note; Meta is never called."""
    n, meta, *_ = env
    stranger = f"+9188{uuid.uuid4().int % 10**8:08d}"
    wa = n.wa
    for r in (await wa.send_text(stranger, "hi", key=f"t_{stranger}"),
              await wa.send_template(stranger, CFG.wa_template_receipt, ["x"], key=f"tp_{stranger}"),
              await wa.send_audio(stranger, b"OggS", "audio/ogg", key=f"a_{stranger}")):
        assert isinstance(r, Refused) and r.reason == "not_allowlisted"
    # Through the notifier: a customer with a stranger's phone gets no receipt.
    await give_phone(db, shop, stranger)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    assert meta.calls == []
    # An empty allowlist allows nobody, the allowlisted phone included.
    none = WhatsApp(db, dataclasses.replace(CFG, wa_recipient_allowlist=()), transport=meta, secrets=secrets_fake, now=clock)
    r = await none.send_text(phone, "hi", key=f"t0_{phone}")
    assert isinstance(r, Refused) and r.reason == "not_allowlisted" and meta.calls == []


def test_allowlist_env_parsing(monkeypatch):
    monkeypatch.setenv("WA_RECIPIENT_ALLOWLIST", " +91 90000 00001, 919000000002 ,")
    from app.config import Settings as S
    assert S().wa_recipient_allowlist == ("+919000000001", "+919000000002")
    monkeypatch.setenv("WA_RECIPIENT_ALLOWLIST", "")
    assert S().wa_recipient_allowlist == ()


async def test_no_window_error_is_terminal(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    meta.script.append(httpx.Response(400, json={"error": {"code": 131047, "message": "Re-engagement"}}))
    assert (await n.sweep(shop_id=shop)) == {"FAILED": 1}
    assert isinstance(await n.send_receipt(shop, 1), Refused)
    assert len(meta.calls) == 1


async def test_server_error_retries_then_sends_once(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    meta.script.append(httpx.Response(503, json={"error": {"code": 2, "message": "down"}}))
    assert (await n.sweep(shop_id=shop)) == {"RETRY": 1}
    assert (await n.sweep(shop_id=shop)) == {"DONE": 1}
    assert len(meta.sent()) == 2 and (await outbox_state(db, shop))["attempts"] == 2


async def test_network_error_never_auto_resends(env, db, shop, clock, phone):
    """Meta may have accepted the message: an unknown outcome must not turn into a double receipt."""
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    meta.script.append(httpx.ReadTimeout("slow"))
    assert (await n.sweep(shop_id=shop)) == {"RETRY": 1}
    assert (await n.sweep(shop_id=shop)) == {"DONE": 1}                     # Duplicate -> DONE, no new call
    assert len(meta.calls) == 1


# ---------------------------------------------------------------- reminders and /pay
async def test_schedule_reminder_task_id_and_time(env, shop):
    n, _, tasks, _ = env
    assert await n.schedule_reminder(shop, "cus_ramesh_sharma", "2026-12-11") == Ok("created")
    assert await n.schedule_reminder(shop, "cus_ramesh_sharma", "2026-12-11") == Ok("exists")
    tid = task_id(shop, "cus_ramesh_sharma", "2026-12-11")
    assert len(tid) == 32 and tid == hashlib.sha256(f"rem|{shop}|cus_ramesh_sharma|2026-12-11".encode()).hexdigest()[:32]
    url, body, when = tasks.tasks[tid]
    assert url == "https://api.test/internal/tasks/reminder" and body["due_date"] == "2026-12-11"
    assert when.astimezone(IST).hour == 10 and when.astimezone(IST).date().isoformat() == "2026-12-11"


async def test_reminder_skips_zero_balance(env, db, shop, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=0)
    assert await n.send_reminder(shop, "cus_ramesh_sharma", "2026-12-11") == Refused("nothing_due")
    assert meta.calls == []


async def test_reminder_free_text_inside_window(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=125000)
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() + timedelta(hours=3)}, merge=True)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)
    [body] = meta.sent()
    i = body["interactive"]
    assert body["type"] == "interactive" and i["type"] == "cta_url" and "₹1,250 baaki" in i["body"]["text"]
    assert i["action"]["name"] == "cta_url" and i["action"]["parameters"]["display_text"] == "₹1,250 Pay karein"
    assert i["action"]["parameters"]["url"].startswith("https://api.test/pay/")


# ---------------------------------------------------------------- proof
async def test_proof_rules(env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone)
    ogg = b"OggS" + bytes(24) + b"OpusHead" + bytes([1, 1]) + b"\x05" * 200   # mono OpusHead
    ref = await clips.put(shop, ogg, "audio/ogg")
    await add_entry(db, shop, clock, seq=1, clip_sha=ref.sha256)
    await add_entry(db, shop, clock, seq=2, proof="UNCONFIRMED")
    assert await n.send_proof(shop, "cus_ramesh_sharma", 2) == Refused("no_proof")
    assert await n.send_proof(shop, "cus_ramesh_sharma", 1) == Refused("no_window")
    assert meta.calls == []
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() + timedelta(hours=1)}, merge=True)
    assert isinstance(await n.send_proof(shop, "cus_ramesh_sharma", 1), Ok)
    kinds = [b["type"] for b in meta.sent()]
    assert kinds == ["text", "audio"] and meta.sent("audio")[0]["audio"]["voice"] is True
    assert "/proof/" in meta.sent("text")[0]["text"]["body"]
    assert isinstance(await n.send_proof(shop, "cus_ramesh_sharma", 1), Duplicate)   # same day: once
    assert len(meta.sent()) == 2


FIXTURES = __import__("pathlib").Path(__file__).resolve().parents[1] / "fixtures"
CHROME_WEBM = FIXTURES / "chrome_mediarecorder_opus.webm"     # recorded by Chrome 156 MediaRecorder, 5 Dec
# The WebM sample is audio, so .gitignore keeps it out of the public repo: these tests skip there.
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not CHROME_WEBM.exists(),
                                  reason="ffmpeg or the local Chrome WebM sample is missing")


def packet_md5s(data: bytes, fmt: str) -> list[str]:
    """MD5 of every audio packet, read without decoding (framemd5 on a stream copy)."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", fmt, "-i", "pipe:0", "-map", "0:a", "-c:a", "copy",
                        "-f", "framemd5", "pipe:1"], input=data, capture_output=True, check=True)
    return [ln.rsplit(",", 1)[1].strip() for ln in r.stdout.decode().splitlines() if ln and not ln.startswith("#")]


@needs_ffmpeg
async def test_remux_real_chrome_webm_is_stream_copy():
    from app.notifier.remux import opus_channels, webm_to_ogg
    webm = CHROME_WEBM.read_bytes()
    assert webm[:4] == bytes.fromhex("1a45dfa3")
    ogg = await webm_to_ogg(webm)
    assert ogg and ogg[:4] == b"OggS" and opus_channels(ogg) == 1
    # No re-encode: the Opus packets inside are byte-identical.
    assert packet_md5s(webm, "webm") == packet_md5s(ogg, "ogg") and len(packet_md5s(ogg, "ogg")) >= 30   # 1.9 s of 60 ms frames
    assert await webm_to_ogg(b"OggS" + b"\x00" * 50) is None                 # not WebM
    assert await webm_to_ogg(bytes.fromhex("1a45dfa3") + b"\x00" * 50) is None  # broken WebM


@needs_ffmpeg
async def test_proof_chrome_webm_goes_as_voice_note_and_hash_stays_on_original(env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone)
    webm = CHROME_WEBM.read_bytes()
    ref = await clips.put(shop, webm, "audio/webm")
    e = await add_entry(db, shop, clock, seq=1, clip_sha=ref.sha256)
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() + timedelta(hours=1)}, merge=True)
    assert isinstance(await n.send_proof(shop, "cus_ramesh_sharma"), Ok)          # 0 = latest confirmed credit
    assert [b["type"] for b in meta.sent()] == ["text", "audio"]
    assert meta.sent("audio")[0]["audio"]["voice"] is True
    [(_, _, up)] = [c for c in meta.calls if c[1].endswith("/media")]
    name, sent_bytes, mime = up["files"]["file"]
    assert sent_bytes[:4] == b"OggS" and mime.startswith("audio/ogg")
    assert "/proof/" in meta.sent("text")[0]["text"]["body"] and e["entry_hash"][:12] in meta.sent("text")[0]["text"]["body"]
    assert await clips.get(shop, ref.sha256) == webm                              # stored clip untouched
    assert (await db.collection("shops").document(shop).collection("entries").document("00000001").get()
            ).to_dict()["customer_clip_sha256"] == ref.sha256


async def test_proof_unremuxable_clip_goes_as_link_only(env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone)
    ref = await clips.put(shop, bytes.fromhex("1a45dfa3") + b"\x01" * 200, "audio/webm")    # not a real WebM
    await add_entry(db, shop, clock, seq=1, clip_sha=ref.sha256)
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() + timedelta(hours=1)}, merge=True)
    assert isinstance(await n.send_proof(shop, "cus_ramesh_sharma"), Ok)
    assert [b["type"] for b in meta.sent()] == ["text"]
    assert not any(u.endswith("/media") for _, u, _ in meta.calls)


# ---------------------------------------------------------------- HTTP: webhook, internal, /pay, /proof
@pytest.fixture
async def http(db, shop, clock, env):
    n, meta, tasks, clips = env
    token = secrets.token_urlsafe(32)
    auth = ShopAuth(db)
    await auth.register(token, shop)
    deps = Deps(cfg=CFG, ledger=Ledger(db, CFG, now=clock), clips=clips, verifier=None, voice=None, owner=None,
                auth=auth, notifier=n, secrets=secrets_fake,
                oidc=lambda h: "sa@test" if h == "Bearer good-oidc" else None,
                ge=GeAuth(db, lambda h: "agent@test" if h == "Bearer ge-good" else None))
    await db.collection("ge_users").document(f"owner-{shop}@example.com").set({"shop_id": shop})
    app.state.deps, app.state.last, app.state.bg = deps, {}, set()
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                          headers={"Authorization": f"Bearer {token}"})
    yield c
    await c.aclose()
    app.state.deps = None


def signed(payload: dict) -> tuple[bytes, dict]:
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Hub-Signature-256": sig, "Content-Type": "application/json"}


def inbound(phone: str, text: str, mid: str | None = None) -> dict:
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "messages": [{"from": phone.lstrip("+"), "id": mid or f"wamid.in{uuid.uuid4().hex[:8]}",
                                                       "timestamp": "1764900000", "type": "text", "text": {"body": text}}]}}]}]}


async def test_webhook_verify_handshake(http):
    ok = await http.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY,
                                                      "hub.challenge": "12345"})
    assert ok.status_code == 200 and ok.text == "12345"
    bad = await http.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "x",
                                                       "hub.challenge": "1"})
    assert bad.status_code == 403


async def test_webhook_signature_window_and_nahi(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)                                              # receipt sent (template)
    raw, headers = signed(inbound(phone, "Nahi"))
    assert (await http.post("/webhooks/whatsapp", content=raw,
                            headers={**headers, "X-Hub-Signature-256": "sha256=" + "0" * 64})).status_code == 401
    clock.advance(3600)
    assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    cus = (await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").get()).to_dict()
    assert cus["window_open_until"] > clock()
    e = (await db.collection("shops").document(shop).collection("entries").document("00000001").get()).to_dict()
    assert e["dispute_status"] == "DISPUTED"
    assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200   # Meta retry: no-op


async def test_webhook_status_update(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    msg = (await db.collection("messages").document(f"rcpt-{shop}-1").get()).to_dict()
    payload = {"entry": [{"changes": [{"field": "messages", "value": {"statuses": [
        {"id": msg["wamid"], "status": "delivered", "recipient_id": phone.lstrip("+"), "timestamp": "1"}]}}]}]}
    raw, headers = signed(payload)
    assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    msg = (await db.collection("messages").document(f"rcpt-{shop}-1").get()).to_dict()
    assert msg["last_status"] == "delivered"


async def test_internal_routes_need_oidc(http, env, db, shop, clock, phone):
    assert (await http.post("/internal/cron/outbox-sweep")).status_code == 401
    assert (await http.post("/internal/cron/outbox-sweep", headers={"Authorization": "Bearer bad"})).status_code == 401
    r = await http.post("/internal/tasks/reminder", headers={"Authorization": "Bearer good-oidc"},
                        json={"shop_id": shop, "customer_id": "cus_raju", "due_date": "2026-12-11"})
    assert r.status_code == 200 and r.json()["reason"] == "no_phone"


async def test_reminder_pay_link_redirects_to_upi(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=12050)
    await db.collection("shops").document(shop).set({"vpa": "gupta@upi", "name": "Gupta Kirana"}, merge=True)
    r = await http.post("/internal/tasks/reminder", headers={"Authorization": "Bearer good-oidc"},
                        json={"shop_id": shop, "customer_id": "cus_ramesh_sharma", "due_date": "2026-12-11"})
    assert r.json()["result"] == "Ok"
    [body] = meta.sent("template")
    params = [p["text"] for p in body["template"]["components"][0]["parameters"]]
    assert params[:3] == ["Ramesh Sharma", "Gupta Kirana", "120.50"] and params[3].startswith("https://api.test/pay/")
    path = params[3].removeprefix("https://api.test")
    r = await http.get(path, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "upi://pay?pa=gupta@upi&pn=Gupta%20Kirana&am=120.50&cu=INR&tn=BolKhata"
    clock.advance(8 * 86400)
    assert (await http.get(path, follow_redirects=False)).status_code == 404
    assert (await http.get("/pay/not-a-token", follow_redirects=False)).status_code == 404


async def test_proof_route_and_page(http, env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone)
    ref = await clips.put(shop, b"OggS" + b"\x06" * 100, "audio/ogg")
    e = await add_entry(db, shop, clock, seq=1, clip_sha=ref.sha256)
    r = await http.post("/v1/customers/cus_ramesh_sharma/proof", json={"op_id": str(uuid.uuid4())})
    assert r.status_code == 409 and r.json()["error"] == "no_window"
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() + timedelta(hours=1)}, merge=True)
    r = await http.post("/v1/customers/cus_ramesh_sharma/proof", json={"op_id": str(uuid.uuid4()), "seq": 1})
    assert r.status_code == 200 and r.json()["wamid"].startswith("wamid.")
    link = meta.sent("text")[0]["text"]["body"].split("Sunein: ")[1]
    page = await http.get(link.removeprefix("https://api.test"))
    assert page.status_code == 200 and e["entry_hash"] in page.text and "storage.test" in page.text
    assert page.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------- Gemini Enterprise path
async def test_ge_path_scoped_by_allow_list(http, db, shop, phone):
    ge = {"Authorization": "Bearer ge-good", "X-GE-User": f"Owner-{shop}@example.com"}
    r = await http.get("/v1/customers/resolve", params={"name": "Ramesh Sharma ji"}, headers=ge)
    assert r.status_code == 200 and r.json()["customer_id"] == "cus_ramesh_sharma"
    r = await http.get("/v1/customers/resolve", params={"name": "Sharma ji"}, headers=ge)
    assert r.json()["customer_id"] is None and len(r.json()["candidates"]) == 2 and "?" in r.json()["say"]
    r = await http.get("/v1/customers/cus_ramesh_sharma/balance", headers=ge)
    assert r.status_code == 200 and "say" in r.json()
    r = await http.get("/v1/shop/summary", headers=ge)
    assert r.status_code == 200 and r.json()["say"].startswith("Aaj")
    r = await http.post("/v1/customers/cus_ramesh_sharma/reminder", json={"op_id": str(uuid.uuid4())}, headers=ge)
    assert r.status_code == 409 and r.json()["error"] == "no_phone"        # seed gave no phone in tests
    # Unknown user, bad caller, and a PWA-only write route.
    assert (await http.get("/v1/shop/summary", headers={**ge, "X-GE-User": "stranger@example.com"})).status_code == 403
    assert (await http.get("/v1/shop/summary", headers={**ge, "Authorization": "Bearer nope"})).status_code == 401
    r = await http.post("/v1/turns", data={"op_id": str(uuid.uuid4())}, files={"audio": ("a.ogg", b"OggS" + bytes(300), "audio/ogg")},
                        headers=ge)
    assert r.status_code == 401


async def test_runlog_route_stores_timings(http, db, shop):
    row = {"run_id": "20261205T1", "step": "turn", "status": 200, "kind": "proposal", "client_ms": 1840,
           "capture_ms": 120, "timings_ms": {"agent": 1290, "total": 1530}, "cost_inr": 0.057, "net": "4g"}
    r = await http.post("/v1/runlog", json=row)
    assert r.status_code == 200 and r.json()["saved"] is True
    docs = [d.to_dict() async for d in db.collection("shops").document(shop).collection("runlog").stream()]
    assert len(docs) == 1 and docs[0]["timings_ms"]["agent"] == 1290 and docs[0]["shop_id"] == shop
    bad = await http.post("/v1/runlog", json=row, headers={"Authorization": "Bearer nope-nope-nope-nope-nope"})
    assert bad.status_code == 401


async def test_assume_window_flag_is_allowlist_only(db, shop, clock, phone):
    """Demo flag: free text without our window record, but only for allowlisted numbers."""
    meta = FakeMeta()
    cfg = cfg_for(phone, wa_assume_window=True)
    n = Notifier(db, WhatsApp(db, cfg, transport=meta, secrets=secrets_fake, now=clock), cfg,
                 enqueuer=FakeTasks(), now=clock)
    await give_phone(db, shop, phone)
    assert n._window_open({"phone_e164": phone}) is True
    assert n._window_open({"phone_e164": "+919100000000"}) is False       # not on the allowlist
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    [body] = meta.sent()
    assert body["type"] == "interactive" and body["to"] == phone          # receipt with buttons (window assumed)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)
    assert meta.sent()[-1]["type"] == "interactive"
    # Flag off: no window record -> template, as before.
    off = cfg_for(phone)
    assert Notifier(db, WhatsApp(db, off, transport=meta, secrets=secrets_fake, now=clock), off,
                    enqueuer=FakeTasks(), now=clock)._window_open({"phone_e164": phone}) is False


async def test_webhook_inbound_failure_lets_meta_retry(http, env, db, shop, clock, phone, monkeypatch):
    """Review M1: a failed NAHI must not be marked seen, or Meta's retry is skipped and the dispute is lost."""
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    mid = f"wamid.inRETRY{uuid.uuid4().hex[:8]}"
    raw, headers = signed(inbound(phone, "NAHI", mid=mid))
    real = n.handle_customer_reply

    async def boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(n, "handle_customer_reply", boom)
    try:
        r = await http.post("/webhooks/whatsapp", content=raw, headers=headers)
        assert r.status_code >= 500                                          # Meta retries on 5xx
    except RuntimeError:
        pass
    assert not (await db.collection("inbound").document(mid).get()).exists
    monkeypatch.setattr(n, "handle_customer_reply", real)
    assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    e = (await db.collection("shops").document(shop).collection("entries").document("00000001").get()).to_dict()
    assert e["dispute_status"] == "DISPUTED"


async def test_webhook_status_for_deleted_record_does_not_block_nahi(http, env, db, shop, clock, phone):
    """Review M2: after a demo reset deletes message records, a late status must not fail the batch."""
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    old = f"wamid.OLD{uuid.uuid4().hex[:8]}"
    await db.collection("wamids").document(old).set({"key": f"rcpt-gone-{old}"})          # record deleted
    payload = inbound(phone, "nahi")
    payload["entry"][0]["changes"][0]["value"]["statuses"] = [
        {"id": old, "status": "delivered", "recipient_id": phone.lstrip("+"), "timestamp": "1"}]
    raw, headers = signed(payload)
    assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    e = (await db.collection("shops").document(shop).collection("entries").document("00000001").get()).to_dict()
    assert e["dispute_status"] == "DISPUTED"


async def test_malformed_internal_reminder_body_is_400(http):
    """Minor fix: a bad body is a 400 (Cloud Tasks stops), never a 500 retry loop."""
    for body in (b"not json", b"{}", b"[1, 2]"):
        r = await http.post("/internal/tasks/reminder", content=body,
                            headers={"Authorization": "Bearer good-oidc", "Content-Type": "application/json"})
        assert r.status_code == 400, body


async def test_resolve_store_down_is_503(http, monkeypatch):
    """Minor fix: /v1/customers/resolve answers 503 {dependency: store} on a store outage, not 500."""
    from app.main import app as the_app

    async def down(shop_id):
        raise RuntimeError("store down")
    monkeypatch.setattr(the_app.state.deps.ledger, "customers", down)
    r = await http.get("/v1/customers/resolve", params={"name": "Sharma ji"})
    assert r.status_code == 503 and r.json()["dependency"] == "store"


# ---------------------------------------------------------------- buttons (6 Dec): Sahi hai, Galat hai, pay claim
class FakeVoice:
    async def speak(self, text, deadline, request_id=""):
        from app.voice.voice import SpeakResult
        return SpeakResult(text, None, "browser", "ok", 0)


def tap(phone: str, rid: str, title: str) -> dict:
    """Webhook for a reply-button tap (Meta: messages[].interactive.button_reply {id, title})."""
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "messages": [{"from": phone.lstrip("+"), "id": f"wamid.tap{uuid.uuid4().hex[:8]}",
                                                       "timestamp": "1764900000", "type": "interactive",
                                                       "context": {"from": "PN", "id": "wamid.receipt"},
                                                       "interactive": {"type": "button_reply",
                                                                       "button_reply": {"id": rid, "title": title}}}]}}]}]}


async def open_window(db, shop, clock, cus="cus_ramesh_sharma"):
    await db.collection("shops").document(shop).collection("customers").document(cus).set(
        {"window_open_until": clock() + timedelta(hours=3)}, merge=True)


async def entry_doc(db, shop, seq=1):
    return (await db.collection("shops").document(shop).collection("entries").document(f"{seq:08d}").get()).to_dict()


async def balance_of(db, shop, cus="cus_ramesh_sharma"):
    return (await db.collection("shops").document(shop).collection("customers").document(cus).get()).to_dict()["balance_paise"]


async def test_window_closed_receipt_stays_template(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    assert [b["type"] for b in meta.sent()] == ["template"]


async def test_sahi_hai_sends_followup_once(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=145000)
    await open_window(db, shop, clock)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    for _ in range(2):                                                       # double tap: one follow-up
        raw, headers = signed(tap(phone, "ack:1", "Sahi hai"))
        assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    rcpt, cta, btn = meta.sent()
    assert rcpt["interactive"]["type"] == "button"
    assert cta["interactive"]["type"] == "cta_url"
    assert cta["interactive"]["body"]["text"].startswith("Dhanyavaad Ramesh Sharma ji. Kul baaki ₹1,450.")
    assert cta["interactive"]["action"]["parameters"]["display_text"] == "₹1,450 Pay karein"
    assert [b["reply"] for b in btn["interactive"]["action"]["buttons"]] == [{"id": "paid:1", "title": "Maine pay kar diya"}]
    assert (await entry_doc(db, shop))["ack_status"] == "ACKED"
    assert await balance_of(db, shop) == 145000


async def test_typed_ha_sahi_h_acknowledges(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await open_window(db, shop, clock)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    await n.handle_webhook(inbound(phone, "Ha sahi h"))
    assert (await entry_doc(db, shop))["ack_status"] == "ACKED"
    assert len(meta.sent()) == 3


async def test_galat_hai_disputes_and_sends_own_clip(http, env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone)
    await open_window(db, shop, clock)
    ogg = b"OggS" + bytes(24) + b"OpusHead" + bytes([1, 1]) + b"\x05" * 200
    ref = await clips.put(shop, ogg, "audio/ogg")
    e = await add_entry(db, shop, clock, clip_sha=ref.sha256)
    await n.sweep(shop_id=shop)
    for _ in range(2):
        raw, headers = signed(tap(phone, "dis:1", "Galat hai"))
        assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    assert (await entry_doc(db, shop))["dispute_status"] == "DISPUTED"
    assert await balance_of(db, shop) == 20000                               # balance unchanged
    sent = meta.sent()
    assert [b["type"] for b in sent] == ["interactive", "audio", "text"]     # receipt, own clip, text: once
    assert all(b["to"] == phone for b in sent)
    assert sent[1]["audio"]["voice"] is True
    assert sent[2]["text"]["body"].startswith("Ye aapki ") and f"Hash {e['entry_hash'][:12]}" in sent[2]["text"]["body"]
    assert "₹200 aata confirm kiya tha" in sent[2]["text"]["body"]
    assert sum(u.endswith("/media") for _, u, _ in meta.calls) == 1


async def test_galat_hai_without_proof_sends_text_only(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone)
    await open_window(db, shop, clock)
    await add_entry(db, shop, clock, proof="UNCONFIRMED")
    await n.sweep(shop_id=shop)
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai"))
    assert meta.sent()[-1]["text"]["body"] == "Is entry ka voice proof nahi hai; dukaan pe baat karein."
    assert not any(u.endswith("/media") for _, u, _ in meta.calls)


async def test_button_for_another_customers_entry_is_ignored(env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone)
    await open_window(db, shop, clock)
    ref = await clips.put(shop, b"OggS" + bytes(24) + b"OpusHead" + bytes([1, 1]) + b"\x05" * 200, "audio/ogg")
    await add_entry(db, shop, clock, seq=2, cus="cus_verma", clip_sha=ref.sha256)   # Verma's clip
    await n.handle_webhook(tap(phone, "dis:2", "Galat hai"))
    await n.handle_webhook(tap(phone, "ack:2", "Sahi hai"))
    e = await entry_doc(db, shop, 2)
    assert e["dispute_status"] == "NONE" and "ack_status" not in e
    assert meta.sent() == [] and not any(u.endswith("/media") for _, u, _ in meta.calls)


async def make_claim(n, db, shop, clock, phone):
    await give_phone(db, shop, phone, balance=20000)
    await open_window(db, shop, clock)
    for _ in range(2):                                                       # double tap: one claim
        await n.handle_webhook(tap(phone, "paid:1", "Maine pay kar diya"))
    claims = [d.to_dict() async for d in db.collection("shops").document(shop).collection("claims").stream()]
    assert len(claims) == 1 and claims[0]["state"] == "PENDING" and claims[0]["source"] == "customer_claim"
    assert claims[0]["amount_paise"] == 20000


async def test_claim_never_commits_alone(env, db, shop, clock, phone):
    n, meta, *_ = env
    await make_claim(n, db, shop, clock, phone)
    assert await balance_of(db, shop) == 20000
    assert [d async for d in db.collection("shops").document(shop).collection("entries").stream()] == []
    assert meta.sent() == []


async def test_claim_owner_haan_commits_payment_and_receipt(env, db, shop, clock, phone):
    from app.gateway import claims
    n, meta, *_ = env
    await make_claim(n, db, shop, clock, phone)
    ledger = Ledger(db, n.cfg, now=clock)
    [c] = await claims.pending(n, shop)
    assert c["text"] == "Ramesh Sharma kehte hain ₹200 UPI se de diya. Confirm karein?"
    body = await claims.decide(ledger, FakeVoice(), n, shop, "cus_ramesh_sharma", True)
    assert body["outcome"] == "committed" and body["balance_paise"] == 0
    again = await claims.decide(ledger, FakeVoice(), n, shop, "cus_ramesh_sharma", True)
    assert again.get("duplicate") is True                                   # double Haan: one payment
    entries = [d.to_dict() async for d in db.collection("shops").document(shop).collection("entries").stream()]
    assert [(e["type"], e["amount_paise"]) for e in entries] == [("PAYMENT", 20000)]
    assert await balance_of(db, shop) == 0
    await n.sweep(shop_id=shop)
    [rcpt] = meta.sent()
    assert rcpt["text"]["body"] == "₹200 mil gaye. Kul baaki ₹0. Dhanyavaad!"
    assert await claims.pending(n, shop) == []


async def test_claim_owner_nahi_leaves_balance(env, db, shop, clock, phone):
    from app.gateway import claims
    n, meta, *_ = env
    await make_claim(n, db, shop, clock, phone)
    ledger = Ledger(db, n.cfg, now=clock)
    body = await claims.decide(ledger, FakeVoice(), n, shop, "cus_ramesh_sharma", False)
    assert body["outcome"] == "rejected"
    assert await balance_of(db, shop) == 20000
    assert [b["text"]["body"] for b in meta.sent()] == ["Payment abhi nahi dikha, dukaan pe baat karein."]
    assert (await claims.decide(ledger, FakeVoice(), n, shop, "cus_ramesh_sharma", True)).get("duplicate") is True
    assert await balance_of(db, shop) == 20000


async def test_demo_reset_keeps_window(db, shop, clock, monkeypatch, phone):
    from scripts.demo_reset import reset
    monkeypatch.setenv("WA_TEST_RECIPIENT", phone)
    await reset(db, shop)
    until = clock() + timedelta(hours=5)
    await open_window(db, shop, clock)
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": until}, merge=True)
    await db.collection("shops").document(shop).collection("claims").document("cus_ramesh_sharma").set({"state": "PENDING"})
    await reset(db, shop)
    cus = (await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").get()).to_dict()
    assert cus["window_open_until"] == until and cus["balance_paise"] == 125000
    assert [d async for d in db.collection("shops").document(shop).collection("claims").stream()] == []

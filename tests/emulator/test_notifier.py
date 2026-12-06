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
                          wa_phone_number_id="PNID", tasks_service_account="sa@test",
                          auto_accept_payments=True)   # the default (owner verifies) has its own tests
APP_SECRET, VERIFY = "app-secret-test", "verify-test"
SECRETS = {CFG.secret_wa_token: "tok-test", CFG.secret_wa_app_secret: APP_SECRET, CFG.secret_wa_verify_token: VERIFY}


class FakeMeta:
    """Records every call; replies from a script (default: success with a new wamid)."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.script: list = []
        self.media: dict[str, bytes] = {}           # inbound media id -> bytes (Meta: GET id -> url, GET url)

    async def __call__(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if method == "GET":
            if url.startswith("https://lookaside.test/"):
                data = self.media.get(url.rsplit("/", 1)[1])
                return httpx.Response(200, content=data) if data else httpx.Response(404)
            mid = url.rsplit("/", 1)[1]
            if mid in self.media:
                return httpx.Response(200, json={"url": f"https://lookaside.test/{mid}", "mime_type": "image/jpeg"})
            return httpx.Response(404, json={})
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


class FakeReader:
    """Stands in for the Gemini screenshot read: fields scripted per image bytes."""

    def __init__(self):
        self.fields: dict[bytes, dict | None] = {}

    async def read(self, image, mime, deadline):
        return self.fields.get(image)


@pytest.fixture
def env(db, shop, clock, phone):
    meta, tasks, clips = FakeMeta(), FakeTasks(), ClipStore(MemoryBackend())
    cfg = cfg_for(phone)
    wa = WhatsApp(db, cfg, transport=meta, secrets=secrets_fake, now=clock)
    n = Notifier(db, wa, cfg, enqueuer=tasks, now=clock, clips=clips, reader=FakeReader())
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
    t = body["interactive"]["body"]["text"]
    shop_name = (await db.collection("shops").document(shop).get()).to_dict()["name"]
    assert t == f"Namaste Ramesh Sharma ji, {n._when(clock())} baje {shop_name} mein ₹200 aata udhaar likha gaya. Kul baaki ₹200."
    assert (await rstate(db, shop, 1)) == "PENDING"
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
    assert (await rstate(db, shop, 1)) == "DISPUTED"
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
    await give_phone(db, shop, phone, balance=145000)   # ₹1,250 opening + a pending ₹200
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


async def test_inbound_failure_replies_and_sweep_retries_then_dead(http, env, db, shop, clock, phone, monkeypatch):
    """A failing handler never leaves the customer unanswered: polite reply + owner card now, the 5-minute
    sweep processes the stored message again (max 3 tries)."""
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
    assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    assert meta.sent()[-1]["text"]["body"] == "Shukriya, humein mil gaya. Gupta ji jald confirm karenge."
    [card] = await n.alerts(shop)
    assert card["error"] is True and card["text"].startswith("Customer ka message process nahi hua: Ramesh Sharma ji, text,")
    assert (await db.collection("inbound").document(mid).get()).to_dict()["state"] == "FAILED"
    monkeypatch.setattr(n, "handle_customer_reply", real)
    r = await http.post("/internal/cron/outbox-sweep", headers={"Authorization": "Bearer good-oidc"})
    assert r.json().get("inbound_DONE") == 1
    assert (await rstate(db, shop, 1)) == "DISPUTED" and await n.alerts(shop) == []
    # Three failures in a row -> DEAD, the owner card stays.
    mid2 = f"wamid.inDEAD{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(n, "handle_customer_reply", boom)
    await n.handle_webhook(inbound(phone, "galat", mid=mid2))
    clock.advance(600)
    await n.sweep_inbound()
    await n.sweep_inbound()
    d = (await db.collection("inbound").document(mid2).get()).to_dict()
    assert (d["state"], d["attempts"]) == ("DEAD", 3)
    assert await n.sweep_inbound() == {}
    assert len(await n.alerts(shop)) == 1
    assert sum(1 for t in texts(meta) if t.startswith("Shukriya, humein mil gaya")) == 2   # one per message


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
    assert (await rstate(db, shop, 1)) == "DISPUTED"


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


# ---------------------------------------------------------------- flow.md (6 Dec): receipts, payments, disputes
# One test per row of the scenario table (docs/FLOW.md section 7): test_sNN_*.
class FakeVoice:
    async def speak(self, text, deadline, request_id=""):
        from app.voice.voice import SpeakResult
        return SpeakResult(text, None, "browser", "ok", 0)


def tap(phone: str, rid: str, title: str, ctx: str | None = None, kind: str = "button_reply") -> dict:
    """Webhook for a reply-button / list tap (Meta: interactive.button_reply|list_reply {id, title}, context.id)."""
    m = {"from": phone.lstrip("+"), "id": f"wamid.tap{uuid.uuid4().hex[:8]}", "timestamp": "1764900000",
         "type": "interactive", "interactive": {"type": kind, kind: {"id": rid, "title": title}}}
    if ctx:
        m["context"] = {"from": "PN", "id": ctx}
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "messages": [m]}}]}]}


def image(phone: str, media_id: str, mid: str | None = None) -> dict:
    """Webhook for an inbound image (Meta: type image, image {id, mime_type})."""
    m = {"from": phone.lstrip("+"), "id": mid or f"wamid.img{uuid.uuid4().hex[:8]}", "timestamp": "1764900000",
         "type": "image", "image": {"id": media_id, "mime_type": "image/jpeg"}}
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "messages": [m]}}]}]}


def tone_ogg(freq: int, secs: float = 1.0) -> bytes:
    exe = shutil.which("ffmpeg")
    return subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000",
                           "-t", str(secs), "-ac", "1", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
                          capture_output=True, check=True).stdout


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


async def open_window(db, shop, clock, cus="cus_ramesh_sharma"):
    await db.collection("shops").document(shop).collection("customers").document(cus).set(
        {"window_open_until": clock() + timedelta(hours=3)}, merge=True)


async def entry_doc(db, shop, seq=1):
    return (await db.collection("shops").document(shop).collection("entries").document(f"{seq:08d}").get()).to_dict()


async def cus_doc(db, shop, cus="cus_ramesh_sharma"):
    return (await db.collection("shops").document(shop).collection("customers").document(cus).get()).to_dict()


async def balance_of(db, shop, cus="cus_ramesh_sharma"):
    return (await cus_doc(db, shop, cus))["balance_paise"]


async def rstate(db, shop, seq):
    s = await db.collection("shops").document(shop).collection("receipts").document(f"{seq:08d}").get()
    return s.to_dict()["state"] if s.exists else None


async def rcpt_wamid(db, shop, seq):
    return (await db.collection("messages").document(f"rcpt-{shop}-{seq}").get()).to_dict()["wamid"]


async def entries_of(db, shop):
    return sorted([d.to_dict() async for d in db.collection("shops").document(shop).collection("entries").stream()],
                  key=lambda e: e["seq"])


async def events_of(db, shop):
    return [d.to_dict() async for d in db.collection("shops").document(shop).collection("events").stream()]


def texts(meta) -> list[str]:
    """Every customer-visible text we sent (free text, interactive body, list rows, template params)."""
    out = []
    for b in meta.sent():
        if b["type"] == "text":
            out.append(b["text"]["body"])
        elif b["type"] == "interactive":
            i = b["interactive"]
            out.append(i["body"]["text"])
            a = i.get("action") or {}
            out += [x["reply"]["title"] for x in a.get("buttons", [])]
            out += [f"{r['title']} {r.get('description', '')}" for sec in a.get("sections", []) for r in sec["rows"]]
            if "parameters" in a:
                out.append(a["parameters"]["display_text"])
    return out


async def setup_receipts(n, db, shop, clock, phone, count=1, balance=None, clips=None, with_audio=False,
                         proof="CONFIRMED"):
    """count ₹200 aata credits with receipts sent inside the window (balance = opening + credits)."""
    await give_phone(db, shop, phone, balance=20000 * count if balance is None else balance)
    await open_window(db, shop, clock)
    owner = cust = None
    if with_audio:
        owner = (await clips.put(shop, tone_ogg(300), "audio/ogg")).sha256
        cust = (await clips.put(shop, tone_ogg(1200), "audio/ogg")).sha256
    for seq in range(1, count + 1):
        await add_entry(db, shop, clock, seq=seq, clip_sha=cust, proof=proof)
        if owner:
            await db.collection("shops").document(shop).collection("entries").document(f"{seq:08d}").update(
                {"owner_clip_sha256": owner})
    await n.sweep(shop_id=shop)


async def real_credits(n, db, shop, clock, phone, count=2):
    """Real ledger commits (hash chain intact): count ₹200 atta credits, receipts swept."""
    from app.ledger.guard import ProposalArgs
    await give_phone(db, shop, phone, balance=0)
    await open_window(db, shop, clock)
    ledger = Ledger(db, n.cfg, now=clock)
    for _ in range(count):
        p = await ledger.create_proposal(shop, ProposalArgs(type="CREDIT", customer_ref="cus_ramesh_sharma",
                                                            amount_inr=200, item="atta", confidence=1.0), "o" * 64)
        await ledger.commit_unconfirmed(shop, p.value["proposal"]["id"])
    await n.sweep(shop_id=shop)
    return ledger


VPA = "gupta@upi"


def good_fields(clock, amount=1450.0, utr="412345678901", vpa=VPA):
    return {"readable": True, "payee_vpa": vpa, "payee_name": "Gupta Kirana", "amount_inr": amount,
            "status": "SUCCESS", "utr_or_txn_id": utr, "datetime": clock().astimezone(IST).isoformat(), "app": "PhonePe"}


async def opened_link(http, n, db, shop, clock, phone, balance=145000):
    """Customer owes `balance`; the Pay link is sent and opened (flow.md B1). Returns the token."""
    await give_phone(db, shop, phone, balance=balance)
    await open_window(db, shop, clock)
    await db.collection("shops").document(shop).set({"vpa": VPA, "name": "Gupta Kirana"}, merge=True)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)
    tok = n.wa.transport.sent()[-1]["interactive"]["action"]["parameters"]["url"].rsplit("/", 1)[1]
    assert (await http.get(f"/pay/{tok}", follow_redirects=False)).status_code == 302
    return tok


async def send_shot(n, meta, phone, data: bytes, fields, mid=None):
    media_id = f"m{uuid.uuid4().hex[:10]}"
    meta.media[media_id] = data
    n.reader.fields[data] = fields
    await n.handle_webhook(image(phone, media_id, mid))


async def claims_of(db, shop):
    return [d.to_dict() async for d in db.collection("shops").document(shop).collection("payment_claims").stream()]


# ---- Flow A ------------------------------------------------------------------------------------------
async def test_s01_two_receipts_ack_first_pays_first_only(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=2)               # balance ₹400
    await n.handle_webhook(tap(phone, "ack:1", "Sahi hai", ctx=await rcpt_wamid(db, shop, 1)))
    assert [await rstate(db, shop, s) for s in (1, 2)] == ["ACKNOWLEDGED", "PENDING"]
    cta = meta.sent()[-1]["interactive"]
    w = n._when(clock())
    assert cta["body"]["text"] == (f"Dhanyavaad Ramesh Sharma ji, {w} wali ₹200 aata entry confirm ho gayi. Abhi ₹200 "
                                   f"baaki hai. {w[0].upper() + w[1:]} wali ₹200 aata entry ka jawab abhi baaki hai.")
    assert cta["action"]["parameters"]["display_text"] == "₹200 Pay karein"
    tok = cta["action"]["parameters"]["url"].rsplit("/", 1)[1]
    assert (await n.read_token("pay", tok))["amount_paise"] == 20000      # the second (pending) is not billed
    assert not any("Maine pay kar diya" in t for t in texts(meta))         # no "paid" button before paying
    d = await n.due(shop, "cus_ramesh_sharma")
    assert (d.payable, d.total, [r["seq"] for r in d.pending]) == (20000, 40000, [2])


async def test_s02_five_identical_galat_on_fourth(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=5)
    ctx = await rcpt_wamid(db, shop, 4)
    await n.handle_webhook(tap(phone, "dis:2", "Galat hai", ctx=ctx))      # the tapped message wins over the id
    assert [await rstate(db, shop, s) for s in range(1, 6)] == ["PENDING"] * 3 + ["DISPUTED", "PENDING"]
    ask = (await db.collection("messages").document(f"disp-{shop}-4-ask").get()).to_dict()
    assert ask["seq"] == 4 and ask["purpose"] == "dispute_proof"          # the proof is the 4th's
    assert not (await db.collection("messages").document(f"disp-{shop}-2-ask").get()).exists
    assert [await balance_of(db, shop)] == [100000]                        # ledger untouched


async def test_s03_typed_nahi_three_pending_asks_with_a_list(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=3)
    await n.handle_webhook(inbound(phone, "nahi"))
    assert [await rstate(db, shop, s) for s in (1, 2, 3)] == ["PENDING"] * 3   # no guess
    lst = meta.sent()[-1]["interactive"]
    assert lst["type"] == "list" and lst["body"]["text"] == "Kaunsi entry galat hai?"
    rows = lst["action"]["sections"][0]["rows"]
    assert [r["id"] for r in rows] == ["dis:3", "dis:2", "dis:1"]
    assert rows[0]["title"] == f"{n._when(clock())} · ₹200" and rows[0]["description"] == "aata ₹200"
    assert all(len(r["title"]) <= 24 and "#" not in r["title"] for r in rows)
    await n.handle_webhook(tap(phone, "dis:2", rows[1]["title"], kind="list_reply"))
    assert [await rstate(db, shop, s) for s in (1, 2, 3)] == ["PENDING", "DISPUTED", "PENDING"]


# ---- Flow C ------------------------------------------------------------------------------------------
async def test_s04_galat_proof_haan_resolves_with_new_receipt(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=1)
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx=await rcpt_wamid(db, shop, 1)))
    assert (await n.due(shop, "cus_ramesh_sharma")).payable == 0
    before = len(meta.sent())
    await n.handle_webhook(tap(phone, "res:1", "Haan, sahi hai"))
    [cta] = meta.sent()[before:]
    w = n._when(clock())
    assert cta["interactive"]["body"]["text"] == f"Shukriya Ramesh Sharma ji, {w} wali ₹200 aata entry aapne sahi maani. Abhi ₹200 baaki hai."
    assert cta["interactive"]["action"]["parameters"]["display_text"] == "₹200 Pay karein"
    assert await rstate(db, shop, 1) == "RESOLVED_BY_CUSTOMER"
    assert (await n.due(shop, "cus_ramesh_sharma")).payable == 20000      # back in payable
    ev = sorted((e["to"], e["actor"]) for e in await events_of(db, shop))
    assert ev == [("DISPUTED", "customer"), ("RESOLVED_BY_CUSTOMER", "customer")]
    hist = (await db.collection("shops").document(shop).collection("receipts").document("00000001").get()).to_dict()
    assert [h["to"] for h in hist["state_history"]] == ["PENDING", "DISPUTED", "RESOLVED_BY_CUSTOMER"]


async def test_s05_escalate_owner_entry_galat_thi_reverses(env, db, shop, clock, phone):
    from app.ledger.hashing import verify_chain
    n, meta, *_ = env
    ledger = await real_credits(n, db, shop, clock, phone, count=2)
    await n.handle_webhook(tap(phone, "ack:1", "Sahi hai", ctx=await rcpt_wamid(db, shop, 1)))
    await n.handle_webhook(tap(phone, "dis:2", "Galat hai", ctx=await rcpt_wamid(db, shop, 2)))
    await n.handle_webhook(tap(phone, "esc:2", "Gupta ji se baat"))
    assert await rstate(db, shop, 2) == "ESCALATED"
    [card] = await n.escalated(shop)
    w = n._when(clock())
    assert card["seq"] == 2 and card["text"] == f"Ramesh Sharma ji ko {w} wali ₹200 atta entry par aapatti hai. Baat karke theek karein."
    before = len(meta.sent())
    r = await n.owner_decides(ledger, shop, 2, False)
    assert r["outcome"] == "reversed" and r["reversal_seq"] == 3
    es = await ledger.entries(shop)
    assert [(e["seq"], e["type"]) for e in es] == [(1, "CREDIT"), (2, "CREDIT"), (3, "REVERSAL")]
    assert es[2]["reverses_seq"] == 2 and es[2]["item"] == "#2 hataya"
    assert verify_chain(es)[:2] == (True, 3)                               # entries never edited
    assert es[1]["dispute_status"] == "NONE"
    assert await rstate(db, shop, 2) == "REVERSED" and await balance_of(db, shop) == 20000
    assert (await n.due(shop, "cus_ramesh_sharma")).payable == 20000
    [msg] = meta.sent()[before:]
    assert msg["text"]["body"] == f"{w[0].upper() + w[1:]} wali ₹200 atta entry hata di gayi. Abhi ₹200 baaki hai. Takleef ke liye maafi."
    assert await n.escalated(shop) == []


async def test_s06_escalate_owner_entry_sahi_hai_resolves_with_pay(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=1, balance=145000)   # ₹1,250 opening + ₹200
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx=await rcpt_wamid(db, shop, 1)))
    before = len(meta.sent())
    await n.handle_webhook(tap(phone, "esc:1", "Gupta ji se baat"))
    [esc] = meta.sent()[before:]
    # The disputed ₹200 waits for the owner; the undisputed ₹1,250 is billed now (Pay button).
    assert esc["interactive"]["body"]["text"] == ("Koi baat nahi. Humne Gupta ji ko bata diya hai, wo jald aapse baat karenge. "
                                                  "Tab tak ye ₹200 aapke baaki mein nahi joda gaya hai. Baaki ₹1,250 abhi de sakte hain.")
    assert esc["interactive"]["action"]["parameters"]["display_text"] == "₹1,250 Pay karein"
    await n.handle_webhook(tap(phone, "esc:1", "Gupta ji se baat"))   # double tap: quiet
    assert len(meta.sent()) == before + 1
    # Buttons cannot be disabled on WhatsApp: a different button on an answered receipt says what was chosen.
    w = n._when(clock())
    for rid, title in (("res:1", "Haan, sahi hai"), ("res:1", "Haan, sahi hai"), ("ack:1", "Sahi hai")):
        await n.handle_webhook(tap(phone, rid, title))
    assert [b["text"]["body"] for b in meta.sent()[before + 1:]] == [
        f"{w[0].upper() + w[1:]} wali ₹200 aata entry Gupta ji tak pahuncha di gayi hai. Wo jald aapse baat karenge."] * 2
    before += 2
    ledger = Ledger(db, n.cfg, now=clock)
    assert (await n.owner_decides(ledger, shop, 1, True))["outcome"] == "resolved_by_owner"
    [cta] = meta.sent()[before + 1:]
    w = n._when(clock())
    assert cta["interactive"]["body"]["text"] == f"Gupta ji se baat ke baad {w} wali ₹200 aata entry sahi maani gayi. Abhi ₹1,450 baaki hai."
    assert cta["interactive"]["action"]["parameters"]["display_text"] == "₹1,450 Pay karein"
    assert await rstate(db, shop, 1) == "RESOLVED_BY_OWNER" and await n.escalated(shop) == []


# ---- Flow B ------------------------------------------------------------------------------------------
async def test_s07_pay_link_never_opened_sends_no_request(env, db, shop, clock, phone):
    n, meta, tasks, _ = env
    await give_phone(db, shop, phone, balance=145000)
    await open_window(db, shop, clock)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)
    clock.advance(3600)
    assert not any(k.startswith("shot-") for k in tasks.tasks)
    assert [b["type"] for b in meta.sent()] == ["interactive"]             # the Pay message only


async def test_s08_pay_link_opened_requests_screenshot_90s_later_once(http, env, db, shop, clock, phone):
    n, meta, tasks, _ = env
    tok = await opened_link(http, n, db, shop, clock, phone)
    await http.get(f"/pay/{tok}", follow_redirects=False)                  # opened again: still one task
    shots = {k: v for k, v in tasks.tasks.items() if k.startswith("shot-")}
    assert len(shots) == 1
    [(url, body, when)] = shots.values()
    assert url == "https://api.test/internal/tasks/screenshot-ask" and body["token"] == tok
    assert when == clock() + timedelta(seconds=90)
    ev = [e for e in await events_of(db, shop) if e.get("kind") == "pay_link_opened"]
    assert len(ev) == 1 and ev[0]["amount_paise"] == 145000
    assert (await http.post("/internal/tasks/screenshot-ask", json=body)).status_code == 401   # OIDC only
    for _ in range(2):                                                     # a task retry sends nothing new
        r = await http.post("/internal/tasks/screenshot-ask", headers={"Authorization": "Bearer good-oidc"}, json=body)
        assert r.status_code == 200
    asks = [b for b in meta.sent() if b["type"] == "interactive" and b["interactive"]["type"] == "button"]
    assert len(asks) == 1
    assert asks[0]["interactive"]["body"]["text"] == "Payment ho gaya ho to UPI app ka screenshot yahan bhejein."
    assert asks[0]["interactive"]["action"]["buttons"][0]["reply"] == {"id": "paid:0", "title": "Maine pay kar diya"}
    before = len(meta.sent())
    await n.handle_webhook(tap(phone, "paid:0", "Maine pay kar diya", ctx="wamid.whatever"))
    assert meta.sent()[before:][0]["text"]["body"] == "Kripya UPI app ka payment screenshot bhejein."
    assert await balance_of(db, shop) == 145000                            # a tap never records a payment


async def test_s09_good_screenshot_auto_records_payment_with_undo_card(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone)
    clock.advance(120)
    await send_shot(n, meta, phone, b"shot-good", good_fields(clock))
    [e] = await entries_of(db, shop)
    assert (e["type"], e["amount_paise"], e["source"]) == ("PAYMENT", 145000, "screenshot_verified")
    assert await balance_of(db, shop) == 0
    assert meta.sent()[-1]["text"]["body"] == "Payment mil gaya, dhanyavaad Ramesh Sharma ji! Aapka khata ab ₹0 hai."
    [card] = await n.payment_cards(shop)
    assert card["state"] == "AUTO_ACCEPTED" and card["text"] == "₹1,450 ka payment screenshot se verify hua (UTR …8901)"
    r = await http.get(f"/v1/payments/{card['id']}/image")
    assert r.status_code == 200 and r.content == b"shot-good"
    assert (await http.get("/v1/payments")).json()[0]["id"] == card["id"]


async def test_s10_one_rupee_instead_of_1450_goes_to_review(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-1rs", good_fields(clock, amount=1.0))
    assert await entries_of(db, shop) == [] and await balance_of(db, shop) == 145000
    assert meta.sent()[-1]["text"]["body"] == "Shukriya Ramesh Sharma ji! Gupta ji payment check karke aapko confirm karenge."
    [card] = await n.payment_cards(shop)
    assert card["state"] == "REVIEW"
    assert card["text"] == "Payment check karein: Ramesh Sharma ji ne ₹1 ka screenshot bheja. Mismatch: amount (₹1 vs ₹1,450)."
    r = await http.post(f"/v1/payments/{card['id']}/decision", json={"op_id": str(uuid.uuid4()), "yes": False})   # owner Reject
    assert r.json()["outcome"] == "rejected" and await entries_of(db, shop) == []
    assert meta.sent()[-1]["text"]["body"] == ("Ramesh Sharma ji, Gupta ji ko ye payment abhi account mein nahi dikha. "
                                               "Kripya unse ek baar baat karein.")
    assert await n.payment_cards(shop) == []


async def test_s11_wrong_payee_goes_to_review(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-payee", good_fields(clock, vpa="someone@ybl"))
    [c] = await claims_of(db, shop)
    assert c["state"] == "REVIEW" and c["checks_failed"] == ["payee"]
    assert await entries_of(db, shop) == []
    [card] = await n.payment_cards(shop)
    assert "UPI id (someone@ybl)" in card["text"]
    assert (await n.decide_payment(shop, card["id"], True))["outcome"] == "accepted"   # owner Accept
    [e] = await entries_of(db, shop)
    assert (e["type"], e["amount_paise"], e["source"]) == ("PAYMENT", 145000, "owner_accepted")


async def test_s12_reused_screenshot_or_utr_goes_to_review(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone, balance=300000)
    await n.make_token("pay", {"shop_id": shop, "customer_id": "cus_ramesh_sharma", "amount_paise": 145000}, 7)
    await send_shot(n, meta, phone, b"shot-A", good_fields(clock))
    await send_shot(n, meta, phone, b"shot-A", good_fields(clock))          # the same image again
    await send_shot(n, meta, phone, b"shot-B", good_fields(clock))          # a new image, the same UTR
    states = sorted((c["state"], tuple(c["checks_failed"])) for c in await claims_of(db, shop))
    assert states == [("AUTO_ACCEPTED", ()), ("REVIEW", ("txn_id_reused",)), ("REVIEW", ("txn_id_reused", "image_reused"))]
    assert [e["type"] for e in await entries_of(db, shop)] == ["PAYMENT"]   # recorded once


async def test_s13_unreadable_screenshot_goes_to_review(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"blurry", {"readable": False})
    await send_shot(n, meta, phone, b"model-down", None)                    # model unavailable: same path
    assert sorted(tuple(c["checks_failed"]) for c in await claims_of(db, shop)) == [("unreadable",), ("unreadable",)]
    assert await entries_of(db, shop) == []
    assert all("padha nahi gaya" in c["text"] for c in await n.payment_cards(shop))


async def test_s14_owner_undo_appends_reversal_and_tells_customer(http, env, db, shop, clock, phone):
    from app.ledger.hashing import verify_chain
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-undo", good_fields(clock))
    [card] = await n.payment_cards(shop)
    r = await http.post(f"/v1/payments/{card['id']}/decision", json={"op_id": str(uuid.uuid4()), "yes": False})   # Undo
    assert r.json()["outcome"] == "undone"
    assert (await http.post(f"/v1/payments/{card['id']}/decision", json={"op_id": str(uuid.uuid4()), "yes": False})).json()["duplicate"] is True
    es = await entries_of(db, shop)
    assert [(e["type"], e["item"]) for e in es] == [("PAYMENT", ""), ("REVERSAL", "#1 payment hataya")]
    assert verify_chain(es)[:2] == (True, 2)
    assert await balance_of(db, shop) == 145000
    assert meta.sent()[-1]["text"]["body"] == ("Maaf kijiye Ramesh Sharma ji, ₹1,450 ka payment abhi confirm nahi ho paya. "
                                               "Gupta ji aapse baat karenge. Abhi ₹1,450 baaki hai.")
    assert await n.payment_cards(shop) == []


# ---- every flow ----------------------------------------------------------------------------------------
async def test_s15_double_tap_any_button_one_effect_one_reply(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    ledger = await real_credits(n, db, shop, clock, phone, count=3)
    steps = [("ack:1", "Sahi hai", 1), ("dis:2", "Galat hai", 2), ("res:2", "Haan, sahi hai", None),
             ("dis:3", "Galat hai", 3), ("esc:3", "Gupta ji se baat", None)]
    for rid, title, ctxseq in steps:
        before = len(meta.sent())
        ctx = await rcpt_wamid(db, shop, ctxseq) if ctxseq else None
        for _ in range(2):                                                 # two taps = two different wamids
            await n.handle_webhook(tap(phone, rid, title, ctx=ctx))
        assert len(meta.sent()) - before == 1, rid
    raw, headers = signed(tap(phone, "ack:9", "Sahi hai"))
    for _ in range(2):                                                     # Meta retry of one message
        assert (await http.post("/webhooks/whatsapp", content=raw, headers=headers)).status_code == 200
    assert (await n.owner_decides(ledger, shop, 3, False))["outcome"] == "reversed"
    assert (await n.owner_decides(ledger, shop, 3, True)).get("duplicate") is True
    assert [e["type"] for e in await entries_of(db, shop)].count("REVERSAL") == 1
    to = [e["to"] for e in await events_of(db, shop)]
    assert sorted(to) == sorted(["ACKNOWLEDGED", "DISPUTED", "RESOLVED_BY_CUSTOMER", "DISPUTED", "ESCALATED", "REVERSED"])


async def test_s16_two_customers_at_once_never_mix(db, shop, clock):
    import asyncio
    a, b = f"+9199{uuid.uuid4().int % 10**8:08d}", f"+9198{uuid.uuid4().int % 10**8:08d}"
    meta, cfg = FakeMeta(), dataclasses.replace(CFG, wa_recipient_allowlist=(a, b))
    n = Notifier(db, WhatsApp(db, cfg, transport=meta, secrets=secrets_fake, now=clock), cfg,
                 enqueuer=FakeTasks(), now=clock, clips=ClipStore(MemoryBackend()), reader=FakeReader())
    for ph, cus in ((a, "cus_ramesh_sharma"), (b, "cus_verma")):
        await give_phone(db, shop, ph, cus=cus, balance=20000)
        await db.collection("shops").document(shop).collection("customers").document(cus).set({"name": cus[4:]}, merge=True)
        await open_window(db, shop, clock, cus=cus)
    await add_entry(db, shop, clock, seq=1, cus="cus_ramesh_sharma")
    await add_entry(db, shop, clock, seq=2, cus="cus_verma")
    await n.sweep(shop_id=shop)
    await n.handle_webhook(tap(a, "dis:2", "Galat hai"))                   # A cannot act on B's entry
    await n.handle_webhook(tap(a, "ack:2", "Sahi hai"))
    assert await rstate(db, shop, 2) == "PENDING"
    await asyncio.gather(n.handle_webhook(tap(a, "dis:1", "Galat hai", ctx=await rcpt_wamid(db, shop, 1))),
                         n.handle_webhook(tap(b, "ack:2", "Sahi hai", ctx=await rcpt_wamid(db, shop, 2))))
    assert [await rstate(db, shop, s) for s in (1, 2)] == ["DISPUTED", "ACKNOWLEDGED"]
    to_a = [json.dumps(x, ensure_ascii=False) for x in meta.sent() if x["to"] == a]
    to_b = [json.dumps(x, ensure_ascii=False) for x in meta.sent() if x["to"] == b]
    assert any("Haan, sahi hai" in x for x in to_a) and not any("Haan, sahi hai" in x for x in to_b)
    assert any("Dhanyavaad verma ji" in x for x in to_b) and not any("Dhanyavaad" in x for x in to_a)


async def test_s17_outside_window_templates_only_typed_nahi_works(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=145000)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)
    assert [b["type"] for b in meta.sent()] == ["template", "template"]   # no interactive outside the window
    await n.handle_webhook(inbound(phone, "NAHI"))                          # typed reply opens the window
    assert await rstate(db, shop, 1) == "DISPUTED"
    assert meta.sent()[-1]["type"] == "interactive"                         # the proof question, now in-window


async def test_s18_customer_messages_have_no_hash_or_entry_number(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    ledger = await real_credits(n, db, shop, clock, phone, count=4)
    await n.handle_webhook(tap(phone, "ack:1", "Sahi hai", ctx=await rcpt_wamid(db, shop, 1)))
    await n.handle_webhook(tap(phone, "dis:2", "Galat hai", ctx=await rcpt_wamid(db, shop, 2)))
    await n.handle_webhook(tap(phone, "res:2", "Haan, sahi hai"))
    await n.handle_webhook(tap(phone, "dis:3", "Galat hai", ctx=await rcpt_wamid(db, shop, 3)))
    await n.handle_webhook(tap(phone, "esc:3", "Gupta ji se baat"))
    await n.owner_decides(ledger, shop, 3, False)
    await n.handle_webhook(inbound(phone, "galat"))                         # one pending (#4) -> disputed
    await n.handle_webhook(tap(phone, "esc:4", "Gupta ji se baat"))
    await n.owner_decides(ledger, shop, 4, True)
    hashes = [e["entry_hash"][:8] for e in await ledger.entries(shop)]
    all_text = texts(meta)
    assert len(all_text) > 10
    for t in all_text:
        assert "#" not in t and "Hash" not in t and "Entry" not in t and "entry_" not in t, t
        assert not any(h in t for h in hashes), t


async def test_s19_unconfirmed_entry_disputed_gets_clip_and_no_confirmation_text(env, db, shop, clock, phone):
    n, meta, _, clips = env
    await give_phone(db, shop, phone, balance=20000)
    await open_window(db, shop, clock)
    from app.clipstore.store import object_name
    from app.ledger.hashing import sha256_bytes
    owner = sha256_bytes(b"OggS-owner-only")
    clips.backend.put_if_absent(object_name(shop, owner), b"OggS-owner-only", "audio/ogg")
    await add_entry(db, shop, clock, proof="UNCONFIRMED")
    await db.collection("shops").document(shop).collection("entries").document("00000001").update({"owner_clip_sha256": owner})
    await n.sweep(shop_id=shop)
    import app.notifier.service as svc
    joined_with = []

    async def fake_join(o, c):
        joined_with.append((o, c))
        return b"OggS-joined"
    orig, svc.join_exchange = svc.join_exchange, fake_join
    try:
        await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx=await rcpt_wamid(db, shop, 1)))
    finally:
        svc.join_exchange = orig
    assert joined_with == [(b"OggS-owner-only", None)]                      # shopkeeper clip only
    sent = meta.sent()
    assert [b["type"] for b in sent] == ["interactive", "audio", "interactive"]
    ask = sent[-1]["interactive"]
    w = n._when(clock())
    assert ask["body"]["text"] == (f"{w[0].upper() + w[1:]} wali ₹200 aata entry: is entry ka aapki taraf se voice "
                                   "confirmation nahi hai. Abhi ₹0 baaki hai (₹200 vivaad mein).\n\n"
                                   "Ise sunkar kya ye entry sahi lagti hai?")
    assert [b["reply"] for b in ask["action"]["buttons"]] == [
        {"id": "res:1", "title": "Haan, sahi hai"}, {"id": "esc:1", "title": "Gupta ji se baat"}]


async def test_s20_non_allowlisted_number_never_gets_a_send(db, shop, clock, phone):
    meta = FakeMeta()
    cfg = cfg_for("+919100000001", demo_pay_amount_inr=1)                  # allowlist holds another number
    n = Notifier(db, WhatsApp(db, cfg, transport=meta, secrets=secrets_fake, now=clock), cfg,
                 enqueuer=FakeTasks(), now=clock, clips=ClipStore(MemoryBackend()), reader=FakeReader())
    await give_phone(db, shop, phone, balance=20000)
    await open_window(db, shop, clock)
    await add_entry(db, shop, clock)
    await n.sweep(shop_id=shop)
    await n.send_reminder(shop, "cus_ramesh_sharma", manual=True)
    await n.screenshot_ask(shop, "cus_ramesh_sharma", "tok-x")
    await n.handle_webhook(inbound(phone, "nahi"))
    assert [c for c in meta.calls if c[1].endswith("/messages")] == []
    assert n._charge({"phone_e164": phone}, 20000) == 20000                # the ₹1 demo amount is allowlist-only


async def test_send_dispute_proof_with_real_audio_joins_both_clips(env, db, shop, clock, phone):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    n, meta, _, clips = env
    await setup_receipts(n, db, shop, clock, phone, count=1, clips=clips, with_audio=True)
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx=await rcpt_wamid(db, shop, 1)))
    sent = meta.sent()
    assert [b["type"] for b in sent] == ["interactive", "audio", "interactive"]
    ask = sent[2]["interactive"]["body"]["text"]
    assert ask.startswith(f"{n._when(clock())[0].upper()}") and 'Gupta ji ne kaha "₹200 aata", aur aapne confirm kiya tha.' in ask
    r = (await db.collection("shops").document(shop).collection("receipts").document("00000001").get()).to_dict()
    joined = await clips.get(shop, r["exchange_clip_sha256"])
    assert joined[:4] == b"OggS" and (await entry_doc(db, shop, 1)).get("exchange_clip_sha256") is None


async def test_ack_followup_never_bills_a_disputed_receipt(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=2)
    await n.handle_webhook(tap(phone, "dis:2", "Galat hai", ctx=await rcpt_wamid(db, shop, 2)))
    await n.handle_webhook(tap(phone, "ack:1", "Sahi hai", ctx=await rcpt_wamid(db, shop, 1)))
    cta = meta.sent()[-1]["interactive"]
    assert cta["action"]["parameters"]["display_text"] == "₹200 Pay karein"


async def test_demo_pay_amount_applies_to_allowlisted_phone(db, shop, clock, phone):
    meta, tasks = FakeMeta(), FakeTasks()
    cfg = cfg_for(phone, demo_pay_amount_inr=1)
    n = Notifier(db, WhatsApp(db, cfg, transport=meta, secrets=secrets_fake, now=clock), cfg, enqueuer=tasks, now=clock)
    await give_phone(db, shop, phone, balance=145000)
    await open_window(db, shop, clock)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)
    a = meta.sent()[-1]["interactive"]
    assert "₹1,450 baaki" in a["body"]["text"] and a["action"]["parameters"]["display_text"] == "₹1 Pay karein"


@needs_ffmpeg
async def test_joined_audio_has_both_parts_in_order():
    from app.notifier.remux import join_exchange
    joined = await join_exchange(tone_ogg(300), tone_ogg(1200))
    pcm = subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1",
                          "-ar", "8000", "pipe:1"], input=joined, capture_output=True, check=True).stdout
    import array
    a = array.array("h", pcm)
    assert 2.3 < len(a) / 8000 < 2.6                                         # 1 s + 0.4 s tone + 1 s

    def crossings(x):
        return sum(1 for i in range(1, len(x)) if (x[i - 1] < 0) != (x[i] < 0))
    first, last = crossings(a[800:7200]), crossings(a[-7200:-800])          # 0.8 s windows
    assert 400 < first < 560 and 1700 < last < 2100                          # ~300 Hz then ~1200 Hz


async def test_demo_reset_keeps_window(db, shop, clock, monkeypatch, phone):
    from scripts.demo_reset import reset
    monkeypatch.setenv("WA_TEST_RECIPIENT", phone)
    await reset(db, shop)
    until = clock() + timedelta(hours=5)
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": until}, merge=True)
    await db.collection("shops").document(shop).collection("claims").document("cus_ramesh_sharma").set({"state": "PENDING"})
    await db.collection("shops").document(shop).collection("events").document("00000002-DISPUTED").set({"seq": 2})
    for sub, doc in (("receipts", "00000002"), ("payment_claims", "wamid.x"), ("used_utrs", "412345678901"),
                     ("used_images", "ab" * 32)):
        await db.collection("shops").document(shop).collection(sub).document(doc).set({"x": 1})
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"pay_opened_at": clock(), "pay_opened_amount_paise": 100}, merge=True)
    await reset(db, shop)
    for sub in ("receipts", "payment_claims", "used_utrs", "used_images"):
        assert [d async for d in db.collection("shops").document(shop).collection(sub).stream()] == []
    assert "pay_opened_at" not in await cus_doc(db, shop)
    assert [d async for d in db.collection("shops").document(shop).collection("events").stream()] == []
    cus = await cus_doc(db, shop)
    assert cus["window_open_until"] == until and cus["balance_paise"] == 125000
    assert [d async for d in db.collection("shops").document(shop).collection("claims").stream()] == []


async def test_stale_context_after_reset_is_ignored(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=1)
    old = await rcpt_wamid(db, shop, 1)
    await db.collection("messages").document(f"rcpt-{shop}-1").update({"wamid": "wamid.new"})   # key reused
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx=old))
    assert (await entry_doc(db, shop, 1))["dispute_status"] == "NONE"


# ---------------------------------------------------------------- 6 Dec evening: live bugs + flow.md B rev.
async def test_bug_1311_late_maine_pay_kar_diya_tap_still_replies(env, db, shop, clock, phone):
    """Live 6 Dec 13:11: a second "Maine pay kar diya" tap (on a later message) returned 200 and no reply."""
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=145000)
    await open_window(db, shop, clock)
    await n.handle_webhook(tap(phone, "paid:0", "Maine pay kar diya", ctx="wamid.ask1"))
    await n.handle_webhook(tap(phone, "paid:0", "Maine pay kar diya", ctx="wamid.ask1"))   # double tap: once
    clock.advance(54 * 60)
    await n.handle_webhook(tap(phone, "paid:0", "Maine pay kar diya", ctx="wamid.ask2"))   # the 13:11 tap
    await n.handle_webhook(inbound(phone, "maine pay kar diya"))                           # typed
    assert [t for t in texts(meta)] == ["Kripya UPI app ka payment screenshot bhejein."] * 3


async def test_bug_1537_image_after_demo_reset_gets_reply_and_owner_card(env, db, shop, clock, phone):
    """Live 6 Dec 15:37: the screenshot came after demo_reset deleted the pay link; it was dropped silently."""
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=125000)                     # after reset: no link, no open
    await open_window(db, shop, clock)
    await db.collection("shops").document(shop).set({"vpa": VPA}, merge=True)
    mid = f"wamid.img1537{uuid.uuid4().hex[:8]}"
    await send_shot(n, meta, phone, b"shot-after-reset", good_fields(clock, amount=1.0), mid=mid)
    assert meta.sent()[-1]["text"]["body"] == "Shukriya, humein mil gaya. Gupta ji jald confirm karenge."
    [card] = await n.payment_cards(shop)
    assert card["state"] == "REVIEW" and "haal ka koi Pay link nahi" in card["text"]
    assert await entries_of(db, shop) == []
    stored = (await db.collection("inbound").document(mid).get()).to_dict()
    assert stored["msg"]["image"]["id"] and stored["state"] == "DONE"     # media id kept for a retry


async def test_screenshot_accepted_any_time_with_recent_link_never_opened(env, db, shop, clock, phone):
    """flow.md B rev.: no open needed; a payable balance + a Pay link or reminder from the last 7 days."""
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=145000)
    await open_window(db, shop, clock)
    await db.collection("shops").document(shop).set({"vpa": VPA}, merge=True)
    assert isinstance(await n.send_reminder(shop, "cus_ramesh_sharma", manual=True), Ok)   # link, never opened
    clock.advance(3 * 86400)
    await send_shot(n, meta, phone, b"shot-day3", good_fields(clock))
    assert meta.sent()[-1]["text"]["body"].startswith("Payment mil gaya")
    assert [e["type"] for e in await entries_of(db, shop)] == ["PAYMENT"]


async def test_screenshot_with_only_an_old_link_goes_to_review(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=145000)
    await open_window(db, shop, clock)
    await db.collection("shops").document(shop).set({"vpa": VPA}, merge=True)
    await n.send_reminder(shop, "cus_ramesh_sharma", manual=True)
    clock.advance(8 * 86400)
    await open_window(db, shop, clock)
    await send_shot(n, meta, phone, b"shot-day8", good_fields(clock))
    [c] = await claims_of(db, shop)
    assert c["checks_failed"] == ["no_link"] and await entries_of(db, shop) == []


async def test_nothing_payable_screenshot_goes_to_review_with_reply(env, db, shop, clock, phone):
    n, meta, *_ = env
    await give_phone(db, shop, phone, balance=0)
    await open_window(db, shop, clock)
    await send_shot(n, meta, phone, b"shot-zero", good_fields(clock))
    [c] = await claims_of(db, shop)
    assert c["checks_failed"] == ["nothing_due"]
    assert meta.sent()[-1]["text"]["body"] == "Shukriya, humein mil gaya. Gupta ji jald confirm karenge."


async def test_document_image_is_a_screenshot_pdf_asks_for_photo(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone)
    meta.media["d1"] = b"shot-doc"
    n.reader.fields[b"shot-doc"] = good_fields(clock)
    doc = image(phone, "d1")
    m = doc["entry"][0]["changes"][0]["value"]["messages"][0]
    m["type"], m["document"] = "document", {"id": "d1", "mime_type": "image/png", "filename": "upi.png"}
    del m["image"]
    await n.handle_webhook(doc)
    assert meta.sent()[-1]["text"]["body"].startswith("Payment mil gaya")
    pdf = image(phone, "d2")
    m = pdf["entry"][0]["changes"][0]["value"]["messages"][0]
    m["type"], m["document"] = "document", {"id": "d2", "mime_type": "application/pdf", "filename": "upi.pdf"}
    del m["image"]
    await n.handle_webhook(pdf)
    assert meta.sent()[-1]["text"]["body"] == "Kripya payment ka screenshot photo ki tarah bhejein (document nahi)."


async def test_pay_nudges_two_per_link_cancelled_by_screenshot(http, env, db, shop, clock, phone):
    n, meta, tasks, _ = env
    tok = await opened_link(http, n, db, shop, clock, phone)
    nudges = sorted((v[1]["n"], v[2]) for k, v in tasks.tasks.items() if k.startswith("nudge"))
    assert [x[0] for x in nudges] == [1, 2] and nudges[0][1] == clock() + timedelta(hours=2)
    assert nudges[1][1].astimezone(IST).hour == 11 and nudges[1][1] - clock() >= timedelta(hours=3)
    await http.get(f"/pay/{tok}", follow_redirects=False)                  # opened again: still 2 nudges
    assert sum(k.startswith("nudge") for k in tasks.tasks) == 2
    r = await http.post("/internal/tasks/pay-nudge", headers={"Authorization": "Bearer good-oidc"},
                        json={"shop_id": shop, "customer_id": "cus_ramesh_sharma", "token": tok, "n": 1})
    assert r.json()["result"] == "Ok"
    i = meta.sent()[-1]["interactive"]
    assert i["body"]["text"] == "Namaste Ramesh Sharma ji, payment ho gaya ho to UPI app ka screenshot yahan bhejein. Abhi ₹1,450 baaki hai."
    assert isinstance(await n.pay_nudge(shop, "cus_ramesh_sharma", tok, 1), Duplicate)   # never twice
    # Outside the window the second nudge is the approved reminder template.
    await db.collection("shops").document(shop).collection("customers").document("cus_ramesh_sharma").set(
        {"window_open_until": clock() - timedelta(minutes=1)}, merge=True)
    assert isinstance(await n.pay_nudge(shop, "cus_ramesh_sharma", tok, 2), Ok)
    assert meta.sent()[-1]["type"] == "template"
    # A screenshot after the open cancels any further nudge.
    clock.advance(86400)
    tok2 = await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-cancel", good_fields(clock, amount=7.0))
    assert await n.pay_nudge(shop, "cus_ramesh_sharma", tok2, 1) == Refused("screenshot_received")


async def test_every_inbound_gets_a_reply_stale_tap_and_unknown_text(env, db, shop, clock, phone):
    n, meta, *_ = env
    await setup_receipts(n, db, shop, clock, phone, count=1)
    before = len(meta.sent())
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx="wamid.from-before-reset"))   # stale button
    await n.handle_webhook(inbound(phone, "Hi"))
    new = meta.sent()[before:]
    assert [b["text"]["body"] for b in new] == ["Shukriya, humein mil gaya. Gupta ji jald confirm karenge."] * 2
    assert await rstate(db, shop, 1) == "PENDING"
    cards = await n.alerts(shop)
    assert len(cards) == 2 and any('"Hi"' in c["text"] for c in cards)
    r = await n.dismiss_alert(shop, cards[0]["id"])
    assert r["outcome"] == "dismissed" and len(await n.alerts(shop)) == 1
    # A late tap on a receipt already answered (not a double tap) also gets the reply.
    await n.handle_webhook(tap(phone, "ack:1", "Sahi hai", ctx=await rcpt_wamid(db, shop, 1)))
    clock.advance(600)
    k = len(meta.sent())
    await n.handle_webhook(tap(phone, "ack:1", "Sahi hai", ctx=await rcpt_wamid(db, shop, 1)))
    await n.handle_webhook(tap(phone, "dis:1", "Galat hai", ctx=await rcpt_wamid(db, shop, 1)))   # too late to dispute
    w = n._when(clock() - timedelta(seconds=600))
    assert [b["text"]["body"] for b in meta.sent()[k:]] == [f"{w[0].upper() + w[1:]} wali ₹200 aata entry aap pehle hi sahi maan chuke hain."] * 2
    assert await rstate(db, shop, 1) == "ACKNOWLEDGED"


async def test_unknown_sender_gets_nothing(env, db, shop, clock):
    n, meta, *_ = env
    await n.handle_webhook(inbound("+919100000077", "hello"))
    assert meta.sent() == []


async def test_payee_by_bank_name_when_app_hides_upi_id(http, env, db, shop, clock, phone):
    """Live 6 Dec 16:32: CRED shows the payee's bank name, no UPI id. Pass only on a registered name."""
    n, meta, *_ = env
    await opened_link(http, n, db, shop, clock, phone, balance=435000)
    await n.make_token("pay", {"shop_id": shop, "customer_id": "cus_ramesh_sharma", "amount_paise": 145000}, 7)
    await db.collection("shops").document(shop).set({"payee_bank_names": ["Sunita Gupta"]}, merge=True)
    no_vpa = {**good_fields(clock), "payee_vpa": None, "payee_name": "SUNITA  GUPTA"}
    await send_shot(n, meta, phone, b"cred-shot", no_vpa)
    assert meta.sent()[-1]["text"]["body"].startswith("Payment mil gaya")
    other = {**good_fields(clock, utr="512345678901"), "payee_vpa": None, "payee_name": "Someone Else"}
    await send_shot(n, meta, phone, b"cred-other", other)
    wrong_vpa = {**good_fields(clock, utr="612345678901"), "payee_vpa": "x@ybl", "payee_name": "Sunita Gupta"}
    await send_shot(n, meta, phone, b"cred-wrongvpa", wrong_vpa)
    fails = sorted(tuple(c["checks_failed"]) for c in await claims_of(db, shop) if c["state"] == "REVIEW")
    assert fails == [("payee",), ("payee",)]


def test_payee_ok_rules():
    from app.notifier.payproof import payee_ok
    assert payee_ok({"payee_vpa": "Gupta@UPI "}, "gupta@upi")
    assert not payee_ok({"payee_vpa": "x@ybl", "payee_name": "Sunita Gupta"}, "gupta@upi", ["Sunita Gupta"])
    assert payee_ok({"payee_vpa": None, "payee_name": "sunita gupta."}, "gupta@upi", ["Sunita Gupta"])
    assert not payee_ok({"payee_vpa": None, "payee_name": "Sunita"}, "gupta@upi", ["Sunita Gupta"])
    assert not payee_ok({"payee_vpa": None, "payee_name": "Sunita Gupta"}, "gupta@upi", [])


# ---- owner verifies every payment (user decision 6 Dec) -------------------------------------------------
def owner_verifies(n):
    n.cfg = dataclasses.replace(n.cfg, auto_accept_payments=False)


def test_default_is_owner_verifies_and_real_shop_timers():
    s = Settings()
    assert s.auto_accept_payments is False and s.owner_name == "Gupta ji"
    assert (s.screenshot_ask_delay_s, s.nudge1_delay_s, s.nudge2_delay_s, s.recent_link_days) == (90, 7200, 0, 7)
    assert (s.double_tap_quiet_s, s.inbound_max_attempts, s.pwa_poll_ms, s.demo_pay_amount_inr) == (120, 3, 5000, 0)


async def test_good_screenshot_waits_for_owner_then_named_confirmation(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    owner_verifies(n)
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-ov", good_fields(clock))
    assert await entries_of(db, shop) == [] and await balance_of(db, shop) == 145000     # system never records it
    assert meta.sent()[-1]["text"]["body"] == "Shukriya Ramesh Sharma ji! Gupta ji payment check karke aapko confirm karenge."
    [card] = await n.payment_cards(shop)
    assert card["state"] == "REVIEW" and card["checks_failed"] == [] and "Checks theek" in card["text"]
    r = await http.post(f"/v1/payments/{card['id']}/decision", json={"op_id": str(uuid.uuid4()), "yes": True})
    assert r.json()["outcome"] == "accepted"
    [e] = await entries_of(db, shop)
    assert (e["type"], e["amount_paise"], e["source"]) == ("PAYMENT", 145000, "owner_accepted")
    assert meta.sent()[-1]["text"]["body"] == ("Gupta ji ne ₹1,450 ka payment confirm kar diya. Aapka khata ab ₹0 hai. "
                                               "Dhanyavaad Ramesh Sharma ji!")
    assert await n.payment_cards(shop) == []
    # The accepted UTR and image are now marked used: the same screenshot again is flagged for the owner.
    await give_phone(db, shop, phone, balance=145000)
    await n.make_token("pay", {"shop_id": shop, "customer_id": "cus_ramesh_sharma", "amount_paise": 145000}, 7)
    await send_shot(n, meta, phone, b"shot-ov", good_fields(clock))
    [again] = await n.payment_cards(shop)
    assert set(again["checks_failed"]) == {"txn_id_reused", "image_reused"}


async def test_owner_name_comes_from_the_shop_doc(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    owner_verifies(n)
    await opened_link(http, n, db, shop, clock, phone)
    await db.collection("shops").document(shop).set({"owner_name": "Sharma ji"}, merge=True)
    await send_shot(n, meta, phone, b"shot-name", good_fields(clock, amount=1.0))
    assert meta.sent()[-1]["text"]["body"] == "Shukriya Ramesh Sharma ji! Sharma ji payment check karke aapko confirm karenge."
    assert (await http.get("/v1/config")).json()["owner_name"] == "Sharma ji"


async def test_demo_timers_are_configurable(http, env, db, shop, clock, phone):
    n, meta, tasks, _ = env
    n.cfg = dataclasses.replace(n.cfg, screenshot_ask_delay_s=1, nudge1_delay_s=20, nudge2_delay_s=60)
    await opened_link(http, n, db, shop, clock, phone)
    when = {k.split("-")[0]: v[2] for k, v in tasks.tasks.items() if k.split("-")[0] in ("shot", "nudge1", "nudge2")}
    assert when == {"shot": clock() + timedelta(seconds=1), "nudge1": clock() + timedelta(seconds=20),
                    "nudge2": clock() + timedelta(seconds=60)}


async def test_dashboard_timeline_and_config(http, env, db, shop, clock, phone):
    n, meta, *_ = env
    owner_verifies(n)
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-dash", good_fields(clock))
    d = (await http.get("/v1/dashboard")).json()
    assert d["to_verify"] == 1 and d["total_paise"] == 145000
    [card] = await n.payment_cards(shop)
    await n.decide_payment(shop, card["id"], True)
    d = (await http.get("/v1/dashboard")).json()
    [c] = [c for c in d["customers"] if c["id"] == "cus_ramesh_sharma"]
    assert d["to_verify"] == 0 and c["balance_paise"] == 0 and c["paid_paise"] == 145000 and c["last_payment_at"]
    t = (await http.get("/v1/customers/cus_ramesh_sharma/timeline")).json()
    [e] = t["entries"]
    assert (e["type"], e["source"], e["claim_id"]) == ("PAYMENT", "owner_accepted", card["id"])
    [cl] = t["claims"]
    assert (cl["state"], cl["decided_by"], cl["has_image"], cl["fields"]["utr_or_txn_id"]) == ("ACCEPTED", "owner", True, "412345678901")
    assert {"REVIEW", "ACCEPTED"} <= {ev["to"] for ev in t["events"]}
    assert (await http.get("/v1/customers/nobody/timeline")).status_code == 404
    cfg = (await http.get("/v1/config")).json()
    assert cfg["pwa_poll_ms"] == 5000 and cfg["owner_name"] == "Gupta ji"


async def test_public_demo_dashboard_is_read_only_and_hides_payment_details(http, env, db, shop, clock, phone):
    """DEMO_PUBLIC_SHOP: no token opens that shop's dashboard read-only. No screenshot, UPI id, payee name
    or UTR leaves the server, and every write and every other route still needs the token."""
    n, meta, *_ = env
    owner_verifies(n)
    await opened_link(http, n, db, shop, clock, phone)
    await send_shot(n, meta, phone, b"shot-public", good_fields(clock))
    app = http._transport.app
    anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    cfg0 = app.state.deps.cfg
    try:
        for path in ("/v1/config", "/v1/dashboard", "/v1/payments", "/v1/customers/cus_ramesh_sharma/timeline"):
            assert (await anon.get(path)).status_code == 401            # off by default
        app.state.deps.cfg = dataclasses.replace(cfg0, demo_public_shop=shop)
        c = (await anon.get("/v1/config")).json()
        assert c["demo"] is True and c["owner_name"] == "Gupta ji"
        assert (await anon.get("/v1/dashboard")).json()["to_verify"] == 1
        [card] = (await anon.get("/v1/payments")).json()
        t = (await anon.get("/v1/customers/cus_ramesh_sharma/timeline")).json()
        for claim in (card, t["claims"][0]):
            assert claim["has_image"] is False and "text" not in claim
            assert claim["fields"]["utr_or_txn_id"] == "hidden" and claim["fields"]["payee_vpa"] in ("hidden", None)
            assert claim["fields"]["amount_inr"] == 1450
        assert "412345678901" not in (await anon.get("/v1/payments")).text + (await anon.get("/v1/customers/cus_ramesh_sharma/timeline")).text
        assert all(e["claim_id"] is None for e in t["entries"])
        assert (await anon.get(f"/v1/payments/{card['id']}/image")).status_code == 401
        assert (await anon.post(f"/v1/payments/{card['id']}/decision", json={"op_id": str(uuid.uuid4()), "yes": True})).status_code == 401
        assert (await anon.get("/v1/customers")).status_code == 401
        assert (await anon.get("/v1/dashboard", headers={"Authorization": "Bearer wrong"})).status_code == 401
        full = (await http.get("/v1/payments")).json()[0]            # the owner still sees everything
        assert full["has_image"] is True and full["fields"]["utr_or_txn_id"] == "412345678901"
        assert (await http.get("/v1/config")).json()["demo"] is False
    finally:
        app.state.deps.cfg = cfg0
        await anon.aclose()

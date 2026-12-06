"""HTTP routes (Service Contracts section 1) end to end: FastAPI app + emulator + fake models."""
from __future__ import annotations

import secrets
import uuid

import httpx
import pytest

from app.agent.owner import OwnerAgent
from app.clipstore.store import ClipStore, MemoryBackend
from app.config import Settings
from app.gateway.auth import ShopAuth
from app.ledger.hashing import sha256_bytes
from app.ledger.store import Ledger
from app.llm import fake
from app.llm.client import GeminiClient, ListSink
from app.main import Deps, app
from app.verifier.verifier import Verifier
from app.voice.voice import Voice

CFG = Settings()
OWNER_AUDIO = b"OggS" + b"\x03" * 400
CUSTOMER_AUDIO = b"OggS" + b"\x04" * 300


def credit(amount=200):
    return fake.ok_tool("propose_credit", {"customer_ref": "cus_ramesh_sharma", "name_heard": "Ramesh Sharma ji",
                                           "item": "aata", "amount_inr": amount, "amount_words": str(amount), "confidence": 0.9})


@pytest.fixture
async def api(db, shop, clock):
    """Returns (client, set_owner_script, set_verifier_script, token)."""
    owner_t, ver_t = fake.FakeTransport(), fake.FakeTransport()
    token = secrets.token_urlsafe(32)
    auth = ShopAuth(db)
    await auth.register(token, shop)
    deps = Deps(cfg=CFG, ledger=Ledger(db, CFG, now=clock), clips=ClipStore(MemoryBackend()),
                verifier=Verifier(GeminiClient(ver_t, ListSink()), CFG),
                voice=Voice(GeminiClient(fake.FakeTransport(*[fake.ok_audio()] * 20), ListSink()), CFG),
                owner=OwnerAgent(GeminiClient(owner_t, ListSink()), CFG), auth=auth)
    app.state.deps, app.state.last = deps, {}
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                               headers={"Authorization": f"Bearer {token}"})
    yield client, owner_t.script, ver_t.script, token
    await client.aclose()
    app.state.deps = None


async def turn(client, audio=OWNER_AUDIO, op=None):
    return await client.post("/v1/turns", data={"op_id": op or str(uuid.uuid4())},
                             files={"audio": ("a.ogg", audio, "audio/ogg")})


async def test_auth_required(api):
    client, *_ = api
    r = await client.get("/v1/customers", headers={"Authorization": "Bearer wrong-token-wrong-token-xx"})
    assert r.status_code == 401
    r = await client.get("/v1/customers", headers={"Authorization": ""})
    assert r.status_code == 401
    assert (await client.get("/healthz")).status_code == 200


async def test_credit_turn_confirm_and_reads(api):
    client, owner, verifier, _ = api
    owner.append(credit(200))
    r = await turn(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "proposal" and body["request_id"].startswith("req_") and "timings_ms" in body
    assert r.headers["X-Request-Id"] == body["request_id"]
    pid = body["proposal"]["id"]

    verifier.append(fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200}))
    r = await client.post(f"/v1/proposals/{pid}/confirm", data={"op_id": str(uuid.uuid4())},
                          files={"audio": ("c.ogg", CUSTOMER_AUDIO, "audio/ogg")})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["outcome"] == "committed" and c["balance_paise"] == 20000 and c["text"] == "Ho gaya. Total ₹200 baaki."

    r = await client.get("/v1/customers/cus_ramesh_sharma/balance")
    assert r.status_code == 200 and r.json()["balance_paise"] == 20000
    r = await client.get("/v1/customers/cus_ramesh_sharma/entries?limit=5")
    assert [e["seq"] for e in r.json()] == [1] and r.json()[0]["item"] == "atta"
    r = await client.get("/v1/customers")
    names = {x["id"]: x["name"] for x in r.json()}
    assert names["cus_ramesh_sharma"] == "Ramesh Sharma ji" and len(names) == 8
    r = await client.get("/v1/shop/verify-chain")
    assert r.json()["ok"] is True and r.json()["entries"] == 1

    r = await client.get(f"/v1/clips/{sha256_bytes(CUSTOMER_AUDIO)}", follow_redirects=False)
    assert r.status_code == 302 and "storage.test" in r.headers["location"]
    assert (await client.get(f"/v1/clips/{'0' * 64}", follow_redirects=False)).status_code == 404

    if c["audio_url"]:
        r = await client.get(c["audio_url"])
        assert r.status_code == 200 and r.content.startswith(b"RIFF")

    r = await client.get("/v1/usage/last-turn")
    last = r.json()
    assert last["kind"] == "confirm" and last["calls"] and {"name", "ms"} <= set(last["hops"][0])


async def test_payment_owner_decision_and_replay(api):
    client, owner, *_ = api
    owner.append(fake.ok_tool("propose_payment", {"customer_ref": "cus_verma", "name_heard": "Verma ji",
                                                  "amount_inr": 100, "amount_words": "sau", "confidence": 0.9}))
    pid = (await turn(client)).json()["proposal"]["id"]
    op = str(uuid.uuid4())
    r = await client.post(f"/v1/proposals/{pid}/owner-decision", json={"op_id": op, "yes": True})
    assert r.status_code == 200 and r.json()["outcome"] == "committed", r.text
    again = await client.post(f"/v1/proposals/{pid}/owner-decision", json={"op_id": op, "yes": True})
    assert again.status_code == 200 and again.json()["duplicate"] is True
    reused = await client.post(f"/v1/proposals/{pid}/owner-decision", json={"op_id": op, "yes": False})
    assert reused.status_code == 409 and reused.json()["error"] == "op_id_reused"
    r = await client.get("/v1/customers/cus_verma/balance")
    assert r.json()["balance_paise"] == -10000                        # paid ahead: "advance ₹100" (D7)


async def test_save_unconfirmed(api):
    client, owner, *_ = api
    owner.append(credit(150))
    pid = (await turn(client)).json()["proposal"]["id"]
    r = await client.post(f"/v1/proposals/{pid}/save-unconfirmed", json={"op_id": str(uuid.uuid4())})
    assert r.status_code == 200 and r.json()["entry"]["proof_status"] == "UNCONFIRMED", r.text


async def test_errors_keep_contract_shapes(api):
    client, owner, *_ = api
    r = await turn(client, audio=b"not audio at all")
    assert r.status_code == 400 and r.json()["error"] == "invalid_audio"
    r = await client.post("/v1/turns", data={"op_id": "nope"}, files={"audio": ("a.ogg", OWNER_AUDIO, "audio/ogg")})
    assert r.status_code == 400
    assert (await client.get("/v1/customers/cus_nobody/balance")).status_code == 404
    assert (await client.get("/v1/customers/cus_nobody/entries")).status_code == 404
    r = await client.post("/v1/proposals/prp_missing/save-unconfirmed", json={"op_id": str(uuid.uuid4())})
    assert r.status_code == 404
    r = await client.post("/v1/customers/cus_ramesh_sharma/proof", json={"op_id": str(uuid.uuid4())})
    assert r.status_code == 503 and r.json()["dependency"] == "notifier"
    owner.extend([fake.rate_limited(), fake.rate_limited()])          # primary, then fallback model
    r = await turn(client)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1, r.text


async def test_other_shop_token_sees_nothing(api, db):
    client, owner, verifier, _ = api
    owner.append(credit(200))
    await turn(client)
    other = secrets.token_urlsafe(32)
    await ShopAuth(db).register(other, "shop_someone_else")
    h = {"Authorization": f"Bearer {other}"}
    assert (await client.get(f"/v1/clips/{sha256_bytes(OWNER_AUDIO)}", headers=h, follow_redirects=False)).status_code == 404
    assert (await client.get("/v1/customers/cus_ramesh_sharma/balance", headers=h)).status_code == 404

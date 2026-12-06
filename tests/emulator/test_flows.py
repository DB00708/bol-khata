"""D11 confirm flow: upload + Verifier in parallel, commit waits for both (emulator)."""
from __future__ import annotations

import time
import uuid

from app.clipstore.store import ClipStore, MemoryBackend
from app.config import Settings
from app.gateway.flows import ConfirmDeps, confirm_credit
from app.ledger.guard import ProposalArgs
from app.ledger.store import Ledger
from app.llm import fake
from app.llm.client import GeminiClient, ListSink
from app.verifier.verifier import Verifier
from app.voice.voice import Voice

CFG = Settings()
AUDIO = b"OggS" + b"\x01" * 200


class SlowBackend(MemoryBackend):
    def __init__(self, delay_s: float, fail: bool = False):
        super().__init__()
        self.delay_s, self.fail = delay_s, fail

    def put_if_absent(self, name, data, mime):
        time.sleep(self.delay_s)                       # runs in a worker thread (asyncio.to_thread)
        if self.fail:
            raise ConnectionError("gcs down")
        return super().put_if_absent(name, data, mime)


async def deps(db, clock, backend, verifier_script, tts_script):
    lg = Ledger(db, CFG, now=clock)
    vclient = GeminiClient(fake.FakeTransport(*verifier_script), ListSink())
    tclient = GeminiClient(fake.FakeTransport(*tts_script), ListSink())
    return ConfirmDeps(lg, ClipStore(backend), Verifier(vclient, CFG), Voice(tclient, CFG))


async def propose(lg, shop):
    r = await lg.create_proposal(shop, ProposalArgs("CREDIT", "cus_ramesh_sharma", 200, 0.93, "atta"), "ownerclip")
    return r.value["proposal"]["id"]


async def test_upload_and_verifier_run_in_parallel(db, shop, clock):
    d = await deps(db, clock, SlowBackend(0.6),
                   [fake.slow(600, fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200}))], [fake.ok_audio()])
    pid = await propose(d.ledger, shop)
    t0 = time.monotonic()
    body = await confirm_credit(d, shop, pid, str(uuid.uuid4()), AUDIO, "audio/ogg")
    elapsed = time.monotonic() - t0
    assert body["outcome"] == "committed" and body["entry"]["seq"] == 1, body
    assert body["timings_ms"]["upload"] >= 580 and body["timings_ms"]["verifier"] >= 580
    assert elapsed < 1.0, f"upload and verifier ran in series: {elapsed:.2f}s"   # 0.6 + 0.6 = 1.2 s in series


async def test_upload_failure_commits_nothing(db, shop, clock):               # invariant 4
    d = await deps(db, clock, SlowBackend(0.05, fail=True),
                   [fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200})], [])
    pid = await propose(d.ledger, shop)
    op = str(uuid.uuid4())
    body = await confirm_credit(d, shop, pid, op, AUDIO, "audio/ogg")
    assert body["status"] == 503 and body["text"] == "Abhi save nahi hua."
    assert await d.ledger.entries(shop) == []
    # the op_id is free again, so the PWA can retry at once
    assert type(await d.ledger.receipts.begin(shop, op, "x")).__name__ == "Ok"


async def test_tts_refusal_still_answers_with_text(db, shop, clock):          # D12
    d = await deps(db, clock, MemoryBackend(),
                   [fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200})], [fake.refused()])
    pid = await propose(d.ledger, shop)
    body = await confirm_credit(d, shop, pid, str(uuid.uuid4()), AUDIO, "audio/ogg")
    assert body["outcome"] == "committed"
    assert (body["tts"], body["tts_reason"], body["audio_url"]) == ("browser", "refused", None)
    assert body["text"] == "Ho gaya. Total ₹200 baaki."


async def test_duplicate_confirm_returns_saved(db, shop, clock):
    d = await deps(db, clock, MemoryBackend(),
                   [fake.ok_json({"affirmation": "YES", "heard_amount_inr": 200})], [fake.ok_audio()])
    pid = await propose(d.ledger, shop)
    op = str(uuid.uuid4())
    first = await confirm_credit(d, shop, pid, op, AUDIO, "audio/ogg")
    again = await confirm_credit(d, shop, pid, op, AUDIO, "audio/ogg")
    assert again["duplicate"] and again["entry"]["seq"] == first["entry"]["seq"]
    assert len(await d.ledger.entries(shop)) == 1

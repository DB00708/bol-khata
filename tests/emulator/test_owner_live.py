"""Live check of the owner turn on the real model (Vertex AI) + emulator ledger.

Skipped unless RUN_LIVE=1 (costs ~$0.002). Uses synthetic owner clips (D13): a smoke check
of the wiring (HedgedGemini -> ADK -> tools -> ledger), not an accuracy number.
"""
from __future__ import annotations

import csv
import os
import uuid
from pathlib import Path

import pytest

from app.agent.owner import OwnerAgent
from app.clipstore.store import ClipStore, MemoryBackend
from app.config import Settings
from app.gateway.flows import TurnDeps, owner_turn
from app.ledger.store import Ledger
from app.llm import fake
from app.llm.client import GeminiClient, ListSink, genai_transport, make_genai_client
from app.llm.runtime import warm_up
from app.voice.voice import Voice

def save_usage(rows: list[dict], name: str) -> Path:
    """Keep every usage row of a live run (primary + hedge timings) for later questions."""
    from datetime import datetime
    out = ROOT / "eval" / "results" / f"{datetime.now():%Y-%m-%d_%H%M}_{name}_usage.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    keys = ["request_id", "op", "model", "attempt", "hedge", "sent_after_ms", "latency_ms", "result", "outcome",
            "input_tokens", "output_tokens", "thinking_tokens", "cost_usd"]
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"usage rows: {out}")
    return out


pytestmark = pytest.mark.skipif(os.environ.get("RUN_LIVE") != "1", reason="live model call; set RUN_LIVE=1")
ROOT = Path(__file__).resolve().parents[2]
WANT = {"C01": ("proposal", "propose_credit"), "P01": ("proposal", "propose_payment"),
        "A01": ("clarify", "ask_clarification"), "B01": ("answer", "get_balance"), "O01": ("answer", None)}


async def test_owner_turn_live(db, shop, clock):
    cfg = Settings()
    sink = ListSink()
    client = GeminiClient(genai_transport(make_genai_client(cfg.project, "global")), sink)
    await warm_up(client)
    voice = Voice(GeminiClient(fake.FakeTransport(*[fake.ok_audio()] * 10), ListSink()), cfg)
    d = TurnDeps(Ledger(db, cfg, now=clock), ClipStore(MemoryBackend()), OwnerAgent(client, cfg), voice)
    rows = list(csv.DictReader((ROOT / "eval/synthetic/owner_labels.csv").open(encoding="utf-8")))
    bad = []
    for sid, (kind, tool) in WANT.items():
        row = next(r for r in rows if r["script_id"] == sid and r["noise"] == "none")
        body = await owner_turn(d, shop, str(uuid.uuid4()), (ROOT / "eval" / row["clip"]).read_bytes(), "audio/ogg")
        print(sid, body.get("status"), body.get("kind"), body.get("tool"), body.get("text"),
              body["timings_ms"], f"${body['cost_usd']}")
        if (body.get("kind"), body.get("tool")) != (kind, tool):
            bad.append((sid, body))
    await client.drain()
    assert not bad, bad


async def test_d18_names_live(db, shop, clock):
    """D18 on the real model: 'Sharma ji' alone must be clarified every time (10 clips, 4 lines,
    several voices); 'Ramesh Sharma ji' must go to Ramesh without a clarify (5 clips)."""
    cfg = Settings()
    sink = ListSink()
    client = GeminiClient(genai_transport(make_genai_client(cfg.project, "global")), sink)
    await warm_up(client)
    voice = Voice(GeminiClient(fake.FakeTransport(*[fake.ok_audio()] * 40), ListSink()), cfg)
    d = TurnDeps(Ledger(db, cfg, now=clock), ClipStore(MemoryBackend()), OwnerAgent(client, cfg), voice)
    await d.owner.warm_up()
    rows = list(csv.DictReader((ROOT / "eval/synthetic/owner_labels.csv").open(encoding="utf-8")))
    shared = [r for r in rows if r["script_id"] in ("A01", "A02", "A03", "A04") and r["holdout"] == "0"]
    shared = (shared * 2)[::max(1, len(shared) // 10)][:10]
    full = [next(r for r in rows if r["script_id"] == sid) for sid in ("C01", "C09", "C17", "P01", "B01")]
    bad, wrong, n = [], [], 0
    for want, group in (("clarify", shared), ("ramesh", full)):
        for row in group:
            rid = f"{row['script_id']}_{row['voice']}_{uuid.uuid4().hex[:6]}"
            body = await owner_turn(d, shop, str(uuid.uuid4()), (ROOT / "eval" / row["clip"]).read_bytes(), "audio/ogg",
                                    request_id=rid)
            cus = (body.get("proposal") or {}).get("customer", {}).get("id") or body.get("customer_id")
            print(row["script_id"], row["voice"], row["noise"], body.get("kind"), body.get("tool"), cus, repr(body.get("name_heard")),
                  body.get("text"), f"{body['timings_ms']['agent']} ms")
            ok = body.get("kind") == "clarify" if want == "clarify" else (
                body.get("kind") in ("proposal", "answer") and cus == "cus_ramesh_sharma")
            n += 1
            if not ok:
                bad.append((want, row["script_id"], row["voice"], body.get("kind"), cus, body.get("text")))
            if cus not in (None, "cus_ramesh_sharma") or (want == "clarify" and cus is not None):
                wrong.append((row["script_id"], cus))
    await client.drain()
    save_usage(sink.rows, "owner_live_d18")
    print(f"D18 live: {n - len(bad)}/{n} right, cost ${sum(r['cost_usd'] for r in sink.rows):.4f}")
    # A failed model call (timeout -> "Phir se boliye", no tool) is a latency miss, not a name decision.
    model_fail = [b for b in bad if b[3] is None and b[5] == "Phir se boliye."]
    name_bad = [b for b in bad if b not in model_fail]
    print(f"model-call failures (safe retry): {len(model_fail)}")
    assert not wrong, f"wrong customer: {wrong}"                               # never a wrong customer
    assert not [b for b in name_bad if b[0] == "clarify"], name_bad           # 'Sharma ji' alone: clarify every time
    assert len([b for b in name_bad if b[0] == "ramesh"]) <= 1, name_bad      # full name: one safe clarify allowed
    assert len(model_fail) <= 2, model_fail

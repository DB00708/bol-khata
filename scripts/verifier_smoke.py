"""Verifier smoke test on labelled clips (default: the synthetic customer set).

This is NOT the ship bar: the ship bar runs on the real recordings (Accuracy tab, D13).
Runs clips one at a time (like real confirms) with the production Verifier (hedge on),
applies the commit rule in code, and writes eval/results/<date>_verifier_<set>.csv.

Usage: uv run python scripts/verifier_smoke.py [--labels eval/synthetic/customer_labels.csv] [--limit N]
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from app.config import settings  # noqa: E402
from app.llm.client import GeminiClient, ListSink, genai_transport, make_genai_client  # noqa: E402
from app.llm.runtime import warm_up  # noqa: E402
from app.verifier.verifier import Verifier  # noqa: E402

INR_PER_USD = 92.97


def expected_commit(row: dict) -> bool:
    return row["verdict"] == "YES" and row["heard_amount"] != "" and int(row["heard_amount"]) == int(row["proposal_amount"])


async def main(labels: Path, limit: int | None) -> None:
    rows = list(csv.DictReader(labels.open(encoding="utf-8")))[: limit or None]
    sink = ListSink()
    client = GeminiClient(genai_transport(make_genai_client(settings.project, "global")), sink)
    await warm_up(client)
    v = Verifier(client, settings)
    out = []
    for i, row in enumerate(rows):
        audio = (ROOT / "eval" / row["clip"]).read_bytes()
        t0 = time.monotonic()
        r = await v.verify(audio, "audio/ogg", t0 + settings.deadline_confirm_ms / 1000, request_id=f"smoke{i}")
        vd = r.verdict
        would_commit = vd.affirmation == "YES" and vd.heard_amount_inr is not None and vd.heard_amount_inr == int(row["proposal_amount"])
        out.append({**row, "pred_affirmation": vd.affirmation, "pred_amount": vd.heard_amount_inr,
                    "pred_item": vd.heard_item, "would_commit": would_commit, "expected_commit": expected_commit(row),
                    "llm_result": r.llm_result, "latency_ms": r.latency_ms})
        if (i + 1) % 25 == 0:
            print(f"  {i + 1}/{len(rows)}")
    await client.drain()

    res_dir = ROOT / "eval" / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    dest = res_dir / f"{datetime.now():%Y-%m-%d_%H%M}_verifier_{labels.parent.name}_{settings.prompt_version}.csv"
    with dest.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, list(out[0].keys()))
        w.writeheader()
        w.writerows(out)

    n = len(out)
    assert n == len(rows) and n > 0, "graded rows must equal label rows (Accuracy tab guard)"
    wrong = [o for o in out if o["would_commit"] and not o["expected_commit"]]
    missed = [o for o in out if o["expected_commit"] and not o["would_commit"]]
    aff_ok = sum(o["pred_affirmation"] == o["verdict"] for o in out)
    lat = sorted(o["latency_ms"] for o in out)
    p95 = lat[min(len(lat) - 1, int(0.95 * len(lat)))]
    hedges = sum(1 for r in sink.rows if r.get("hedge"))
    cost = sum(r["cost_usd"] for r in sink.rows)
    print(f"\nVERIFIER SMOKE TEST ({labels.parent.name}, prompt {settings.prompt_version}) - not the ship bar")
    print(f"clips graded        {n}")
    print(f"wrong commits       {len(wrong)}   (ship bar on the real set: 0)")
    print(f"missed commits      {len(missed)} of {sum(o['expected_commit'] for o in out)} clean YES")
    print(f"affirmation exact   {aff_ok}/{n} = {aff_ok / n:.1%}")
    by = defaultdict(Counter)
    for o in out:
        key = "mismatch" if o["verdict"] == "YES" and not o["expected_commit"] else o["verdict"]
        by[key]["n"] += 1
        by[key]["right"] += (o["would_commit"] == o["expected_commit"]) and (o["pred_affirmation"] == o["verdict"] or key == "mismatch")
    for k, c in sorted(by.items()):
        print(f"  {k:9s} {c['right']}/{c['n']} handled right")
    for col in ("noise", "style"):
        g = defaultdict(list)
        for o in out:
            g[o[col]].append(o["would_commit"] == o["expected_commit"])
        print(f"  by {col}: " + ", ".join(f"{k} {sum(x)}/{len(x)}" for k, x in sorted(g.items())))
    print(f"latency ms          p50 {statistics.median(lat):.0f}  p95 {p95}  max {lat[-1]}  (laptop, sequential, hedge at {settings.hedge_after_s}s)")
    print(f"hedges sent         {hedges}")
    print(f"llm results         {dict(Counter(o['llm_result'] for o in out))}")
    print(f"cost                ${cost:.4f} = ₹{cost * INR_PER_USD:.2f} ({len(sink.rows)} calls incl. warm-up and hedges)")
    for o in wrong:
        print(f"  WRONG COMMIT: {o['clip']} label {o['verdict']} {o['heard_amount']} -> {o['pred_affirmation']} {o['pred_amount']}")
    print(f"results: {dest.relative_to(ROOT)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", default=str(ROOT / "eval" / "synthetic" / "customer_labels.csv"))
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    asyncio.run(main(Path(a.labels), a.limit))

"""Write a device test run (shops/{shop}/runlog, sent by the PWA) to eval/results/<date>_device_run_<run_id>.csv.

Usage:  uv run python scripts/export_runlog.py [--shop shop_gupta] [--run RUN_ID]   (default: latest run)
Prints one line per step and p50/p95 of the round-trip. Timings and labels only; no audio, no tokens.
"""
from __future__ import annotations

import argparse
import csv
import os
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.cloud import firestore  # noqa: E402

from app.config import settings  # noqa: E402,F401  (loads .env)

HOPS = ["receipt", "upload", "customers", "model_sent_at", "agent", "verifier", "commit", "tts", "total"]


def pct(xs: list[int], q: float) -> int | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    ap.add_argument("--run")
    a = ap.parse_args()
    db = firestore.Client(project=os.environ.get("GCP_PROJECT_ID", "bolkhata-demo"))
    rows = [d.to_dict() for d in db.collection("shops").document(a.shop).collection("runlog").stream()]
    if not rows:
        sys.exit("no runlog rows")
    run = a.run or max(r["run_id"] for r in rows)
    rows = sorted((r for r in rows if r["run_id"] == run), key=lambda r: r["at"])
    out = Path("eval/results") / f"{run[:4]}-{run[4:6]}-{run[6:8]}_device_run_{run}.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["at_utc", "step", "status", "kind", "outcome", "capture_ms", "client_ms", *HOPS,
                    "cost_inr", "tts", "net", "device", "text"])
        for r in rows:
            t = r.get("timings_ms") or {}
            w.writerow([r["at"].isoformat()[:19], r["step"], r["status"], r.get("kind"), r.get("outcome"),
                        r.get("capture_ms"), r.get("client_ms"), *[t.get(h) for h in HOPS],
                        r.get("cost_inr"), r.get("tts"), r.get("net"), r.get("device"), r.get("text")])
    for r in rows:
        print(f"{r['at'].isoformat()[11:19]} {r['step']:8} {r['status']} {r.get('outcome') or r.get('kind') or '':10} "
              f"{r.get('client_ms')} ms  ₹{r.get('cost_inr')}  {(r.get('text') or '')[:60]}")
    ms = [r["client_ms"] for r in rows if r.get("client_ms") is not None and r["status"] == 200]
    cost = [r["cost_inr"] for r in rows if r.get("cost_inr") is not None]
    print(f"run {run}: {len(rows)} steps, round-trip p50 {pct(ms, .5)} ms, p95 {pct(ms, .95)} ms, "
          f"model cost ₹{sum(cost):.2f}" + (f", median ₹{statistics.median(cost):.3f}/step" if cost else ""))
    print(f"saved {out}")


if __name__ == "__main__":
    main()

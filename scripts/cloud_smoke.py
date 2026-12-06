"""Latency + flow smoke test against the deployed Cloud Run service (asia-south1).

Uses a throwaway test shop (`shop_cloudtest_<date>`) so the demo ledger stays clean, and a
throwaway bearer token that exists only in this process's memory (its hash is registered in
Firestore for the run and revoked at the end). Nothing secret is printed or written.

Each pair = POST /v1/turns with a synthetic owner credit clip, then POST /confirm with a
synthetic customer YES clip whose amount matches. Synthetic clips: latency and wiring, not the
ship bar. Measured from the laptop (client round-trip) and by the server (timings_ms).

Usage: uv run python scripts/cloud_smoke.py --url https://... [--pairs 20]
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import secrets
import statistics
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import httpx  # noqa: E402
from google.cloud import firestore  # noqa: E402

from app.config import settings  # noqa: E402
from app.gateway.auth import ShopAuth, token_hash  # noqa: E402
from scripts.seed_shop import seed  # noqa: E402


def pairs(n: int) -> list[tuple[dict, dict]]:
    cust = [r for r in csv.DictReader((ROOT / "eval/synthetic/customer_labels.csv").open(encoding="utf-8"))
            if r["verdict"] == "YES" and r["noise"] == "none" and r["holdout"] == "0"]
    owner = [r for r in csv.DictReader((ROOT / "eval/synthetic/owner_labels.csv").open(encoding="utf-8"))
             if r["intent"] == "credit" and r["noise"] == "none" and r["holdout"] == "0"]
    out = []
    for c in cust:
        o = [r for r in owner if r["amount_inr"] == c["proposal_amount"]]
        if o:
            out.append((o[len(out) % len(o)], c))
        if len(out) >= n:
            break
    return out


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--pairs", type=int, default=20)
    a = ap.parse_args()
    db = firestore.AsyncClient(project=settings.project)
    shop = f"shop_cloudtest_{datetime.now():%Y%m%d}"
    await seed(db, shop, reset=True)
    token = secrets.token_urlsafe(32)
    await ShopAuth(db).register(token, shop)
    rows = []
    try:
        async with httpx.AsyncClient(base_url=a.url, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            r = await c.get("/v1/customers")                       # also wakes the instance if it slept
            print("customers", r.status_code, len(r.json()))
            for i, (o, cu) in enumerate(pairs(a.pairs), 1):
                rec = {"owner": o["script_id"], "owner_voice": o["voice"], "customer": cu["script_id"],
                       "amount": o["amount_inr"]}
                t = time.monotonic()
                r = await c.post("/v1/turns", data={"op_id": str(uuid.uuid4())},
                                 files={"audio": ("o.ogg", (ROOT / "eval" / o["clip"]).read_bytes(), "audio/ogg")})
                rec["turn_rt_ms"] = int((time.monotonic() - t) * 1000)
                b = r.json()
                rec.update({"turn_status": r.status_code, "kind": b.get("kind"), "tool": b.get("tool"),
                            "turn_server_ms": (b.get("timings_ms") or {}).get("total"),
                            "agent_ms": (b.get("timings_ms") or {}).get("agent"),
                            "model_sent_at": (b.get("timings_ms") or {}).get("model_sent_at"),
                            "turn_tts": b.get("tts_reason"), "turn_cost_usd": b.get("cost_usd")})
                last = (await c.get("/v1/usage/last-turn")).json()
                rec["turn_hedged"] = any(x.get("hedge") for x in last.get("calls", []))
                if b.get("kind") == "proposal":
                    pid = b["proposal"]["id"]
                    t = time.monotonic()
                    r = await c.post(f"/v1/proposals/{pid}/confirm", data={"op_id": str(uuid.uuid4())},
                                     files={"audio": ("c.ogg", (ROOT / "eval" / cu["clip"]).read_bytes(), "audio/ogg")})
                    rec["confirm_rt_ms"] = int((time.monotonic() - t) * 1000)
                    cb = r.json()
                    rec.update({"confirm_status": r.status_code, "outcome": cb.get("outcome") or cb.get("error"),
                                "confirm_server_ms": (cb.get("timings_ms") or {}).get("total"),
                                "verifier_ms": (cb.get("timings_ms") or {}).get("verifier"),
                                "commit_ms": (cb.get("timings_ms") or {}).get("commit"),
                                "confirm_tts": cb.get("tts_reason")})
                    if cb.get("outcome") not in ("committed", None):      # leave no open proposal behind
                        pass
                rows.append(rec)
                print(f"{i:2d} {rec['owner']}->{rec['kind']:8s} turn {rec['turn_rt_ms']:5d} ms (srv {rec['turn_server_ms']}) "
                      f"{'H' if rec['turn_hedged'] else ' '} | confirm {rec.get('confirm_rt_ms', '-')} ms "
                      f"(srv {rec.get('confirm_server_ms', '-')}, verifier {rec.get('verifier_ms', '-')}) {rec.get('outcome', '')}")
            r = await c.get("/v1/shop/verify-chain")
            print("verify-chain", r.json())
    finally:
        await db.collection("shop_tokens").document(token_hash(token)).delete()   # revoke
    out = ROOT / "eval" / "results" / f"{datetime.now():%Y-%m-%d_%H%M}_cloud_smoke.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=sorted({k for r in rows for k in r}))
        w.writeheader()
        w.writerows(rows)

    def line(name, key):
        xs = [r[key] for r in rows if isinstance(r.get(key), int)]
        if xs:
            print(f"{name:28s} n={len(xs):2d} p50 {statistics.median(xs):6.0f}  p95 {pct(xs, .95):6d}  max {max(xs):6d}")
    print("\nCLOUD RUN SMOKE (asia-south1; synthetic clips; laptop -> run.app)")
    line("turn round-trip (client)", "turn_rt_ms")
    line("turn server total", "turn_server_ms")
    line("  agent (model + tool)", "agent_ms")
    line("confirm round-trip (client)", "confirm_rt_ms")
    line("confirm server total", "confirm_server_ms")
    line("  verifier", "verifier_ms")
    line("  commit", "commit_ms")
    print("kinds", {k: sum(r.get("kind") == k for r in rows) for k in {r.get("kind") for r in rows}},
          "outcomes", {k: sum(r.get("outcome") == k for r in rows) for k in {r.get("outcome") for r in rows}},
          "hedged turns", sum(r["turn_hedged"] for r in rows))
    print(f"results: {out.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())

"""Live end-to-end smoke test against the deployed Cloud Run service, on the demo shop.

Run scripts/demo_reset.py before and after. Uses a throwaway bearer token for the shop that exists only in
this process (its hash is registered for the run and deleted at the end); nothing secret is printed.

Steps (synthetic clips that passed the synthetic eval; a turn is retried with the next clip only if the
model got it wrong, and every attempt is logged):
  1 credit   Ramesh Sharma Rs 200 -> read-back -> customer YES 200 -> committed (receipt to the demo phone)
  2 replay   a new Ramesh Rs 200 proposal confirmed with the SAME customer clip -> refused (clip_reused)
  3 payment  Verma ji Rs 100 -> owner says yes -> committed
  4 balance  "Ramesh Sharma ji ka kitna baaki hai" -> answer Rs 1,450
  5 clarify  "Sharma ji ..." -> clarify with both Sharmas
  6 nahi     Pinky didi Rs 120 -> customer NO -> rejected, no new entry
  7 double   Pinky didi Rs 250 -> two confirms at once -> exactly one entry
  8 unconf   Verma ji Rs 55 -> save without proof -> committed (UNCONFIRMED)
  9 chain    /v1/shop/verify-chain -> ok
 10 receipt  the receipt for step 1: Meta's status reaches our webhook (delivered or read)

Only Ramesh Sharma has a phone (the allowlisted demo number), so exactly one real WhatsApp message goes out.
Usage: uv run python scripts/live_smoke.py [--url https://...] [--shop shop_gupta]
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import secrets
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

URL = "https://bolkhata-api-ptqss34j4q-el.a.run.app"
OWNER_RESULTS = ROOT / "eval/results/2026-12-05_1206_eval_synthetic_v2.csv"
CUST_RESULTS = ROOT / "eval/results/2026-12-05_1248_eval_synthetic_v2.csv"


def good_clips(path: Path, script_id: str, n: int = 4) -> list[str]:
    rows = [r for r in csv.DictReader(path.open(encoding="utf-8"))
            if r["script_id"] == script_id and r.get("right") == "True" and r.get("noise") in ("none", "")]
    return [r["clip"] for r in rows[:n]]


class Run:
    def __init__(self, c: httpx.AsyncClient):
        self.c, self.log, self.ok = c, [], {}

    async def turn(self, step: str, script_id: str, want: callable) -> dict | None:
        for clip in good_clips(OWNER_RESULTS, script_id):
            t = time.monotonic()
            r = await self.c.post("/v1/turns", data={"op_id": str(uuid.uuid4())},
                                  files={"audio": ("o.ogg", (ROOT / "eval" / clip).read_bytes(), "audio/ogg")})
            b = r.json()
            self.rec(step, "turn", script_id, clip, r.status_code, t, b)
            if want(b):
                return b
        return None

    async def confirm(self, step: str, pid: str, clip: str, script_id: str) -> tuple[int, dict]:
        t = time.monotonic()
        r = await self.c.post(f"/v1/proposals/{pid}/confirm", data={"op_id": str(uuid.uuid4())},
                              files={"audio": ("c.ogg", (ROOT / "eval" / clip).read_bytes(), "audio/ogg")})
        b = r.json()
        self.rec(step, "confirm", script_id, clip, r.status_code, t, b)
        return r.status_code, b

    def rec(self, step, call, sid, clip, status, t, b):
        self.log.append({"step": step, "call": call, "script_id": sid, "clip": Path(clip).name if clip else "",
                         "status": status, "client_ms": int((time.monotonic() - t) * 1000),
                         "server_ms": (b.get("timings_ms") or {}).get("total"), "kind": b.get("kind"),
                         "outcome": b.get("outcome") or b.get("error"), "text": b.get("text"),
                         "entry_seq": (b.get("entry") or {}).get("seq")})

    def check(self, step: str, cond: bool, detail: str = "") -> None:
        self.ok[step] = bool(cond)
        print(f"{'PASS' if cond else 'FAIL'}  {step:9s} {detail}")


async def head_seq(db, shop) -> int:
    return int(((await db.collection("shops").document(shop).get()).to_dict() or {}).get("head_seq", 0))


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=URL)
    ap.add_argument("--shop", default="shop_gupta")
    a = ap.parse_args()
    db = firestore.AsyncClient(project=settings.project)
    token = secrets.token_urlsafe(32)
    await ShopAuth(db).register(token, a.shop)
    shop = a.shop
    started = datetime.now()
    try:
        async with httpx.AsyncClient(base_url=a.url, timeout=40, headers={"Authorization": f"Bearer {token}"}) as c:
            run = Run(c)
            assert (await c.get("/v1/customers")).status_code == 200
            seq0 = await head_seq(db, shop)

            # 1 credit -> confirm -> commit
            is_ramesh_200 = lambda b: b.get("kind") == "proposal" and b["proposal"]["customer"]["id"] == "cus_ramesh_sharma" \
                and b["proposal"]["amount_paise"] == 20000  # noqa: E731
            b = await run.turn("1 credit", "C01", is_ramesh_200)
            yes200 = good_clips(CUST_RESULTS, "R01")
            committed_seq, used_clip = None, None
            if b:
                for clip in yes200:
                    st, cb = await run.confirm("1 credit", b["proposal"]["id"], clip, "R01")
                    if cb.get("outcome") == "committed":
                        committed_seq, used_clip = cb["entry"]["seq"], clip
                        break
            run.check("1 credit", committed_seq is not None, f"entry #{committed_seq}")

            # 2 replay of the same customer clip
            b = await run.turn("2 replay", "C01", is_ramesh_200)
            st, cb = (await run.confirm("2 replay", b["proposal"]["id"], used_clip, "R01")) if b and used_clip else (0, {})
            run.check("2 replay", cb.get("error") == "clip_reused" and st == 409, f"HTTP {st} {cb.get('error')}")

            # 3 payment -> owner yes
            b = await run.turn("3 payment", "P02", lambda b: b.get("kind") == "proposal" and b["proposal"]["type"] == "PAYMENT"
                               and b["proposal"]["customer"]["id"] == "cus_verma" and b["proposal"]["amount_paise"] == 10000)
            ob = {}
            if b:
                t = time.monotonic()
                r = await c.post(f"/v1/proposals/{b['proposal']['id']}/owner-decision", json={"op_id": str(uuid.uuid4()), "yes": True})
                ob = r.json()
                run.rec("3 payment", "owner-decision", "P02", "", r.status_code, t, ob)
            run.check("3 payment", ob.get("outcome") == "committed", f"entry #{(ob.get('entry') or {}).get('seq')}")

            # 4 balance
            b = await run.turn("4 balance", "B01", lambda b: b.get("kind") == "answer" and b.get("customer_id") == "cus_ramesh_sharma")
            run.check("4 balance", bool(b) and b.get("balance_paise") == 145000, f"{(b or {}).get('text')}")

            # 5 Sharma ji -> clarify
            b = await run.turn("5 clarify", "A01", lambda b: b.get("kind") == "clarify")
            cands = set((b or {}).get("candidates") or [])
            run.check("5 clarify", cands == {"cus_ramesh_sharma", "cus_sunil_sharma"}, f"{(b or {}).get('text')}")

            # 6 nahi -> no commit
            before = await head_seq(db, shop)
            b = await run.turn("6 nahi", "C03", lambda b: b.get("kind") == "proposal" and b["proposal"]["customer"]["id"] == "cus_pinky")
            cb = {}
            if b:
                for clip in good_clips(CUST_RESULTS, "R03"):
                    st, cb = await run.confirm("6 nahi", b["proposal"]["id"], clip, "R03")
                    if cb.get("outcome") == "rejected":
                        break
            run.check("6 nahi", cb.get("outcome") == "rejected" and await head_seq(db, shop) == before,
                      f"outcome {cb.get('outcome')}, head_seq {before} -> {await head_seq(db, shop)}")

            # 7 double confirm -> one entry
            before = await head_seq(db, shop)
            b = await run.turn("7 double", "C11", lambda b: b.get("kind") == "proposal" and b["proposal"]["amount_paise"] == 25000)
            outs = []
            if b:
                clips = good_clips(CUST_RESULTS, "R11")
                res = await asyncio.gather(*(run.confirm("7 double", b["proposal"]["id"], clips[0], "R11") for _ in range(2)))
                outs = [x[1].get("outcome") or x[1].get("error") for x in res]
            after = await head_seq(db, shop)
            run.check("7 double", outs.count("committed") == 1 and after == before + 1, f"{outs}, entries +{after - before}")

            # 8 save without proof
            b = await run.turn("8 unconf", "C02", lambda b: b.get("kind") == "proposal" and b["proposal"]["customer"]["id"] == "cus_verma")
            sb = {}
            if b:
                t = time.monotonic()
                r = await c.post(f"/v1/proposals/{b['proposal']['id']}/save-unconfirmed", json={"op_id": str(uuid.uuid4())})
                sb = r.json()
                run.rec("8 unconf", "save-unconfirmed", "C02", "", r.status_code, t, sb)
            run.check("8 unconf", sb.get("outcome") == "committed" and (sb.get("entry") or {}).get("proof_status") == "UNCONFIRMED",
                      f"entry #{(sb.get('entry') or {}).get('seq')} {(sb.get('entry') or {}).get('proof_status')}")

            # 9 chain
            vc = (await c.get("/v1/shop/verify-chain")).json()
            run.check("9 chain", vc.get("ok") is True, json.dumps({k: vc.get(k) for k in ("ok", "entries")}))

            # 10 receipt delivery via the webhook
            status, deadline = None, time.monotonic() + 90
            key = f"rcpt-{shop}-{committed_seq}"
            while committed_seq and time.monotonic() < deadline:
                m = (await db.collection("messages").document(key).get()).to_dict() or {}
                status = m.get("last_status") or m.get("state")
                if m.get("last_status") in ("delivered", "read") or m.get("state") == "FAILED":
                    break
                await asyncio.sleep(3)
            run.check("10 receipt", status in ("delivered", "read"),
                      f"{key}: {status} ({m.get('kind', '')} {m.get('template', '')}) {m.get('errors') or m.get('reason') or ''}")
            print(f"entries this run: {await head_seq(db, shop) - seq0}")
    finally:
        await db.collection("shop_tokens").document(token_hash(token)).delete()        # revoke
    out = ROOT / "eval" / "results" / f"{started:%Y-%m-%d_%H%M}_live_smoke.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(run.log[0].keys()))
        w.writeheader()
        w.writerows(run.log)
    ms = sorted(r["client_ms"] for r in run.log if r["call"] in ("turn", "confirm"))
    print(f"\nLIVE SMOKE {sum(run.ok.values())}/{len(run.ok)} passed; {len(run.log)} calls; "
          f"client round-trip p50 {ms[len(ms) // 2]} ms, max {ms[-1]} ms\nrun log: {out.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())

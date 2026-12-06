"""Recompute every entry hash of a shop and check the chain (LLD section 4).

Usage:  uv run python scripts/verify_chain.py [--shop shop_gupta] [--tamper SEQ]
Prints OK with the entry count, or the first bad seq, and exits 1 on a break.
--tamper SEQ: tamper demo. Reads the real chain, adds Rs 1 to entry SEQ in a copy held in memory
(the stored ledger is never written), and checks the copy: the break shows at SEQ.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.cloud import firestore  # noqa: E402

from app.config import settings  # noqa: E402,F401
from app.ledger.hashing import verify_chain  # noqa: E402


async def run(shop_id: str, tamper: int | None = None) -> int:
    db = firestore.AsyncClient(project=os.environ.get("GCP_PROJECT_ID", "bolkhata-demo"))
    q = db.collection("shops").document(shop_id).collection("entries").order_by("seq")
    entries = [s.to_dict() async for s in q.stream()]
    ok, n, bad = verify_chain(entries)
    if tamper is not None:
        print(f"real ledger: {'OK' if ok else 'BROKEN'}, {n} entries")
        hit = next((e for e in entries if e["seq"] == tamper), None)
        if hit is None:
            print(f"no entry #{tamper}")
            return 2
        before = hit["amount_paise"]
        hit["amount_paise"] = before + 100
        print(f"edit in a memory copy only: entry #{tamper} amount Rs {before / 100:,.0f} -> Rs {hit['amount_paise'] / 100:,.0f}")
        ok, n, bad = verify_chain(entries)
    if ok:
        head = entries[-1]["entry_hash"] if entries else "0" * 64
        print(f"OK  {shop_id}: {n} entries, head {head[:12]}")
        return 0
    print(f"BROKEN  {shop_id}: first bad seq {bad} (checked {n})")
    return 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    ap.add_argument("--tamper", type=int, help="tamper demo: change entry SEQ in a memory copy, then check")
    a = ap.parse_args()
    sys.exit(asyncio.run(run(a.shop, a.tamper)))


if __name__ == "__main__":
    main()

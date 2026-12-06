"""Tamper demo for the video: check the real hash chain, then edit one entry in a memory copy and check again.

The stored ledger is only read, never written. Two attacks on the copy:
  1. change the amount of entry SEQ by Rs 1           -> entry SEQ no longer matches its own hash
  2. also recompute entry SEQ's hash to hide the edit  -> entry SEQ+1's prev_hash no longer matches

Usage:  uv run python scripts/tamper_demo.py [--shop shop_gupta] [--seq 2] [--plain]
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from google.cloud import firestore  # noqa: E402

from app.ledger.hashing import GENESIS_HASH, entry_hash  # noqa: E402

GREEN, RED, DIM, BOLD, END = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


def table(entries: list[dict], names: dict[str, str], c) -> int | None:
    """Print one line per entry; return the first bad seq (None = chain OK)."""
    prev, first_bad = GENESIS_HASH, None
    for e in entries:
        own = entry_hash(e) == e["entry_hash"]
        link = e["prev_hash"] == prev
        ok = own and link
        why = "" if ok else ("  hash does not match the entry" if not own else "  prev_hash does not match entry before")
        mark = f"{c['G']}OK{c['E']}" if ok else f"{c['R']}BROKEN{why}{c['E']}"
        kind = "credit " if e["type"] == "CREDIT" else "payment"
        print(f"  #{e['seq']:<3} {names.get(e['customer_id'], e['customer_id'])[:16]:16s} {kind} "
              f"Rs {e['amount_paise'] / 100:>7,.0f}   {c['D']}{e['entry_hash'][:12]}{c['E']}   {mark}")
        if not ok and first_bad is None:
            first_bad = e["seq"]
        prev = e["entry_hash"]
    return first_bad


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    ap.add_argument("--seq", type=int, default=2)
    ap.add_argument("--plain", action="store_true", help="no colours")
    a = ap.parse_args()
    c = dict(G="", R="", D="", B="", E="") if a.plain else dict(G=GREEN, R=RED, D=DIM, B=BOLD, E=END)
    db = firestore.AsyncClient(project=os.environ.get("GCP_PROJECT_ID", "bolkhata-demo"))
    shop = db.collection("shops").document(a.shop)
    entries = [s.to_dict() async for s in shop.collection("entries").order_by("seq").stream()]
    names = {s.id: (s.to_dict() or {}).get("name", s.id) async for s in shop.collection("customers").stream()}
    if not any(e["seq"] == a.seq for e in entries):
        sys.exit(f"no entry #{a.seq} in {a.shop}")

    print(f"\n{c['B']}1. The real ledger ({a.shop}, {len(entries)} entries){c['E']}")
    bad = table(entries, names, c)
    print(f"  -> {c['G'] + 'chain OK: every entry matches its hash and links to the one before' + c['E'] if bad is None else c['R'] + f'BROKEN at #{bad}' + c['E']}")

    fake = copy.deepcopy(entries)
    hit = next(e for e in fake if e["seq"] == a.seq)
    before = hit["amount_paise"]
    hit["amount_paise"] = before + 100
    print(f"\n{c['B']}2. Edit a copy: entry #{a.seq} Rs {before / 100:,.0f} -> Rs {hit['amount_paise'] / 100:,.0f}{c['E']}"
          f"  {c['D']}(the stored ledger is not touched){c['E']}")
    bad = table(fake, names, c)
    print(f"  -> {c['R']}caught at #{bad}{c['E']}")

    hit["entry_hash"] = entry_hash(hit)
    print(f"\n{c['B']}3. Also recompute entry #{a.seq}'s hash to hide the edit{c['E']}")
    bad = table(fake, names, c)
    tail = f"caught at #{bad}" if bad else "no later entry to catch it (add one more entry for this step)"
    print(f"  -> {c['R'] if bad else ''}{tail}{c['E']}\n")


if __name__ == "__main__":
    asyncio.run(main())

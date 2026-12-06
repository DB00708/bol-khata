"""Print a shop's entries with proof and dispute status (read-only; for the NAHI -> DISPUTED beat).

Usage:  uv run python scripts/show_entries.py [--shop shop_gupta]
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from google.cloud import firestore  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    a = ap.parse_args()
    db = firestore.AsyncClient(project=os.environ.get("GCP_PROJECT_ID", "bolkhata-demo"))
    shop = db.collection("shops").document(a.shop)
    names = {s.id: (s.to_dict() or {}).get("name", s.id) async for s in shop.collection("customers").stream()}
    async for s in shop.collection("entries").order_by("seq").stream():
        e = s.to_dict()
        print(f"#{e['seq']:<3} {names.get(e['customer_id'], e['customer_id'])[:16]:16s} {e['type'].lower():8s} "
              f"Rs {e['amount_paise'] / 100:>7,.0f}  proof {e.get('proof_status', ''):12s} dispute {e.get('dispute_status', 'NONE')}")


if __name__ == "__main__":
    asyncio.run(main())

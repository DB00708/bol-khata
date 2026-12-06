"""Seed the demo shop with the 8 customers from the Recording Script (Decision Log D2).

Usage:  uv run python scripts/seed_shop.py [--reset]
Writes shops/{DEMO_SHOP_ID} and its customers. --reset also deletes proposals, entries,
used_clips of that shop (demo data only). Phone numbers: only the verified test
recipient gets one; everyone else has none, so no message can reach a stranger.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.cloud import firestore  # noqa: E402

from app.config import settings  # noqa: E402,F401  (loads .env)

CUSTOMERS = [
    # id, name, say_name (spoken), nicknames
    ("cus_ramesh_sharma", "Ramesh Sharma", "Ramesh Sharma ji", ["Sharma ji", "Ramesh ji"]),
    ("cus_sunil_sharma", "Sunil Sharma", "Sunil Sharma ji", ["Sharma ji", "Sunil ji"]),
    ("cus_verma", "Verma ji", "Verma ji", ["Verma"]),
    ("cus_pinky", "Pinky didi", "Pinky didi", ["Pinky"]),
    ("cus_raju", "Raju", "Raju", []),
    ("cus_gupta_aunty", "Gupta aunty", "Gupta aunty", ["Gupta ji"]),
    ("cus_mishra", "Mishra ji", "Mishra ji", ["Mishra"]),
    ("cus_khan", "Khan sahab", "Khan sahab", ["Khan ji"]),
]

# The one customer whose phone is the verified WhatsApp test recipient (demo "Sharma ji").
DEMO_PHONE_CUSTOMER = "cus_ramesh_sharma"


async def seed(db: firestore.AsyncClient, shop_id: str, reset: bool, with_phone: bool = False) -> None:
    """with_phone: give the demo customer the test recipient number (demo shop only; test shops never get one)."""
    shop = db.collection("shops").document(shop_id)
    if reset:
        for sub in ("proposals", "entries", "used_clips", "customers"):
            async for snap in shop.collection(sub).stream():
                await snap.reference.delete()
    await shop.set({
        "name": os.environ.get("DEMO_SHOP_NAME", "Gupta Kirana"),
        "vpa": os.environ.get("UPI_VPA", ""),
        "max_credit_paise": int(os.environ.get("MAX_ENTRY_INR", "10000")) * 100,
        "head_seq": 0, "head_hash": "0" * 64, "open_proposal_id": None,
    }, merge=not reset)
    raw = os.environ.get("WA_TEST_RECIPIENT", "")
    phone = ("+" + "".join(ch for ch in raw if ch.isdigit())) if raw and with_phone else None
    if phone:   # inbound webhook lookup: phone -> (shop, customer); opens the 24 h window
        await db.collection("phones").document(phone).set({"shop_id": shop_id, "customer_id": DEMO_PHONE_CUSTOMER})
    for cid, name, say, nicks in CUSTOMERS:
        await shop.collection("customers").document(cid).set({
            "name": name, "say_name": say, "nicknames": nicks,
            "phone_e164": phone if cid == DEMO_PHONE_CUSTOMER else None,
            "reminder_opt_in": cid == DEMO_PHONE_CUSTOMER,
            "balance_paise": 0, "open_credits": [], "last_seq": 0,
        }, merge=not reset)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    db = firestore.AsyncClient(project=os.environ.get("GCP_PROJECT_ID", "bolkhata-demo"))
    asyncio.run(seed(db, a.shop, a.reset, with_phone=True))
    print(f"seeded {a.shop}: {len(CUSTOMERS)} customers")


if __name__ == "__main__":
    main()

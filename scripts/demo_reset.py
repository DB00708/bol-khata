"""Demo reset in one command: wipe the demo shop and seed it again, ready for the 2-minute script.

Usage:  uv run python scripts/demo_reset.py [--shop shop_gupta] [--yes]

What it does (demo shop only; it refuses any shop id that does not start with "shop_"):
1. Deletes the shop's proposals, entries, used clips, customers, its outbox rows and its WhatsApp
   message records (else the first receipt after a reset is taken as a duplicate of an old one).
2. Seeds the 8 customers (scripts/seed_shop.py), with the demo phone on Ramesh Sharma only, and the
   inbound phone map (so a WhatsApp reply opens the 24 h window and "NAHI" finds the entry).
3. Commits an opening balance of Rs 1,250 for Ramesh Sharma through the real ledger (hash chain
   entry #1, "pichhla hisaab", saved without proof), so the story matches the HLD example.
4. Removes the outbox rows of that seed entry: no receipt or reminder goes out for it.
5. Prints the balance and the chain check.
It keeps each customer's WhatsApp 24 h window (Meta's state) and deletes receipts, payment checks,
reuse guards (UTRs, images), pay links and events.
Cloud Tasks reminders queued before the reset are not deleted; each one re-checks the balance.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.cloud import firestore  # noqa: E402
from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402

from app.config import settings  # noqa: E402  (loads .env)
from app.ledger.guard import ProposalArgs  # noqa: E402
from app.ledger.hashing import verify_chain  # noqa: E402
from app.ledger.store import Ledger  # noqa: E402
from app.results import Ok  # noqa: E402
from scripts.seed_shop import CUSTOMERS, seed  # noqa: E402

OPENING = ("cus_ramesh_sharma", 1250, "pichhla hisaab")


async def delete_where(db, collection: str, field: str, shop: str) -> int:
    n = 0
    async for snap in db.collection(collection).where(filter=FieldFilter(field, "==", shop)).stream():
        await snap.reference.delete()
        n += 1
    return n


async def reset(db, shop: str) -> None:
    outbox = await delete_where(db, "outbox", "payload.shop_id", shop)
    async for m in db.collection("messages").where(filter=FieldFilter("shop_id", "==", shop)).stream():
        w = (m.to_dict() or {}).get("wamid")
        if w:                                   # old buttons must not point at new entries after the reset
            await db.collection("wamids").document(w).delete()
    msgs = await delete_where(db, "messages", "shop_id", shop)
    shop_ref = db.collection("shops").document(shop)
    # Keep the WhatsApp 24 h window: it is Meta's state (the customer's last message), not demo data.
    windows = {}
    async for c in shop_ref.collection("customers").stream():
        w = (c.to_dict() or {}).get("window_open_until")
        if w:
            windows[c.id] = w
    # Receipt states, payment checks, reuse guards and events are keyed by seq / UTR / image hash:
    # a restarted ledger must not inherit them.
    for sub in ("claims", "events", "receipts", "payment_claims", "used_utrs", "used_images", "alerts"):
        async for d in shop_ref.collection(sub).stream():
            await d.reference.delete()
    await delete_where(db, "pay_tokens", "shop_id", shop)
    # Keep shop settings the seed does not know about (registered payee bank names, owner name): they are
    # set by hand in Firestore and are private, so they are never in the repo.
    keep = {k: v for k, v in ((await shop_ref.get()).to_dict() or {}).items() if k in ("payee_bank_names", "owner_name")}
    await seed(db, shop, reset=True, with_phone=True)
    if keep:
        await shop_ref.set(keep, merge=True)
    from google.cloud import firestore as _fs
    async for c in shop_ref.collection("customers").stream():
        await c.reference.update({k: _fs.DELETE_FIELD for k in ("pay_opened_at", "pay_opened_amount_paise", "pay_token")
                                  if k in (c.to_dict() or {})} or {"reset_at": _fs.SERVER_TIMESTAMP})
    for cid, w in windows.items():
        await shop_ref.collection("customers").document(cid).set({"window_open_until": w}, merge=True)
    ledger = Ledger(db, settings)
    cus, amount, item = OPENING
    p = await ledger.create_proposal(shop, ProposalArgs(type="CREDIT", customer_ref=cus, amount_inr=amount,
                                                        item=item, confidence=1.0),
                                     hashlib.sha256(b"bolkhata-demo-opening-balance").hexdigest())
    if not isinstance(p, Ok):
        sys.exit(f"opening balance refused: {p}")
    c = await ledger.commit_unconfirmed(shop, p.value["proposal"]["id"])
    if not isinstance(c, Ok):
        sys.exit(f"opening balance commit failed: {c}")
    seeded = await delete_where(db, "outbox", "payload.shop_id", shop)
    bal = await ledger.balance(shop, cus)
    ok, n, bad = verify_chain(await ledger.entries(shop))
    print(f"reset {shop}: removed {outbox} outbox rows, {msgs} message records; "
          f"{len(CUSTOMERS)} customers; seed outbox rows removed: {seeded}")
    print(f"Ramesh Sharma balance: Rs {bal.value['balance_paise'] // 100 if isinstance(bal, Ok) else bal}")
    print(f"chain: {'OK' if ok else f'BROKEN at seq {bad}'}, {n} entries")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    a = ap.parse_args()
    if not a.shop.startswith("shop_"):
        sys.exit("refusing: demo shop ids start with shop_")
    if not a.yes and input(f"Wipe and re-seed {a.shop}? Type the shop id: ").strip() != a.shop:
        sys.exit("cancelled")
    db = firestore.AsyncClient(project=os.environ.get("GCP_PROJECT_ID", "bolkhata-demo"))
    asyncio.run(reset(db, a.shop))


if __name__ == "__main__":
    main()

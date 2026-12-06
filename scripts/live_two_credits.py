"""Live dispute test setup: 2 x Rs 200 atta for Ramesh Sharma through the deployed API (real owner turn +
customer confirmation, synthetic clips), so 2 receipts with buttons reach the allowlisted demo phone.
Run scripts/demo_reset.py first. Throwaway token in memory only (revoked at the end). 2 WhatsApp sends.
Usage: uv run python scripts/live_two_credits.py [count]   (default 2; 1 = one fresh entry)
"""
from __future__ import annotations

import asyncio
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from google.cloud import firestore  # noqa: E402

from app.config import settings  # noqa: E402
from app.gateway.auth import ShopAuth, token_hash  # noqa: E402
from scripts.live_smoke import CUST_RESULTS, URL, Run, good_clips  # noqa: E402


async def main() -> None:
    db = firestore.AsyncClient(project=settings.project)
    token = secrets.token_urlsafe(32)
    await ShopAuth(db).register(token, "shop_gupta")
    used: set[str] = set()
    try:
        async with httpx.AsyncClient(base_url=URL, timeout=40, headers={"Authorization": f"Bearer {token}"}) as c:
            run = Run(c)
            want = lambda b: b.get("kind") == "proposal" and b["proposal"]["customer"]["id"] == "cus_ramesh_sharma" \
                and b["proposal"]["amount_paise"] == 20000 and "atta" in b["proposal"]["item"]  # noqa: E731
            count = int(sys.argv[1]) if len(sys.argv) > 1 else 2
            for n in range(1, count + 1):
                b = await run.turn(f"credit {n}", "C01", want)
                seq = None
                for clip in [x for x in good_clips(CUST_RESULTS, "R01", 8) if x not in used] if b else []:
                    st, cb = await run.confirm(f"credit {n}", b["proposal"]["id"], clip, "R01")
                    if cb.get("outcome") == "committed":
                        seq, _ = cb["entry"]["seq"], used.add(clip)
                        break
                run.check(f"credit {n}", seq is not None, f"entry #{seq}, balance {cb.get('balance_paise') if seq else '-'}")
                await asyncio.sleep(4)                  # let the outbox send the receipt
    finally:
        await db.collection("shop_tokens").document(token_hash(token)).delete()


if __name__ == "__main__":
    asyncio.run(main())

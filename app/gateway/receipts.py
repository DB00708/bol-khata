"""Idempotency receipts: receipts/{shop}_{op_id} (LLD sections 4, 6, 8).

begin()  -> Ok(None)            first time, or a stale lease taken over
          -> Duplicate(saved)    same op_id, same fingerprint, already DONE
          -> Conflict(op_id_reused | in_progress)
The ledger marks a receipt DONE inside its own commit transaction (mark_done_tx).
"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from google.api_core import exceptions as gexc
from google.cloud import firestore

from app.results import Conflict, Duplicate, Ok


def receipt_id(shop_id: str, op_id: str) -> str:
    return f"{shop_id}_{op_id}"


class Receipts:
    def __init__(self, db: firestore.AsyncClient, lease_s: int = 10,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.db = db
        self.lease_s = lease_s
        self.now = now

    def ref(self, shop_id: str, op_id: str):
        return self.db.collection("receipts").document(receipt_id(shop_id, op_id))

    async def begin(self, shop_id: str, op_id: str, fingerprint: str) -> Ok | Duplicate | Conflict:
        ref = self.ref(shop_id, op_id)
        now = self.now()
        # First use of an op_id: one atomic create(), so of two racing twins exactly one wins.
        # (A read-then-create transaction let both twins abort each other: found 5 Dec.)
        try:
            await ref.create({"fingerprint": fingerprint, "state": "IN_PROGRESS",
                              "lease_until": now + timedelta(seconds=self.lease_s), "created_at": now})
            return Ok(None)
        except gexc.AlreadyExists:
            pass

        @firestore.async_transactional
        async def run(tx):
            snap = await ref.get(transaction=tx)
            if not snap.exists:
                tx.create(ref, {"fingerprint": fingerprint, "state": "IN_PROGRESS",
                                "lease_until": now + timedelta(seconds=self.lease_s),
                                "created_at": now})
                return Ok(None)
            r = snap.to_dict()
            if r.get("fingerprint") != fingerprint:
                return Conflict("op_id_reused")
            if r.get("state") == "DONE":
                return Duplicate(r.get("response"))
            if r.get("lease_until") and r["lease_until"] < now:
                tx.update(ref, {"lease_until": now + timedelta(seconds=self.lease_s)})
                return Ok(None)
            return Conflict("in_progress")

        for attempt in range(2):
            try:
                return await run(self.db.transaction())
            except (gexc.AlreadyExists, gexc.Conflict, gexc.Aborted):
                pass                                   # a twin with the same op_id got there first
            except ValueError as exc:
                # The async client wraps "retries exhausted" in ValueError (async_transaction.py).
                if "Failed to commit transaction" not in str(exc):
                    raise
            if attempt == 0:
                await asyncio.sleep(random.uniform(0.05, 0.15))
        # Still contended: another request with this op_id is in flight right now (found 5 Dec
        # by the concurrent owner-turn test; before, this surfaced as a 500).
        return Conflict("in_progress")

    def mark_done_tx(self, tx, shop_id: str, op_id: str, response: dict[str, Any]) -> None:
        tx.update(self.ref(shop_id, op_id), {"state": "DONE", "response": response})

    async def finish(self, shop_id: str, op_id: str, response: dict[str, Any]) -> None:
        await self.ref(shop_id, op_id).update({"state": "DONE", "response": response})

    async def abandon(self, shop_id: str, op_id: str) -> None:
        """Known failure before any durable effect: free the op_id for an immediate retry."""
        await self.ref(shop_id, op_id).delete()

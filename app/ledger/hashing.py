"""Hash chain (LLD section 4, "Entry hash").

entry_hash = sha256(canonical_json({shop_id, seq, type, customer_id, item, amount_paise,
             owner_clip_sha256, customer_clip_sha256, proof_status, proposal_id, prev_hash}))
keys sorted, no spaces, UTF-8. prev_hash of seq 1 = 64 zeros.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

GENESIS_HASH = "0" * 64

HASHED_FIELDS = (
    "shop_id", "seq", "type", "customer_id", "item", "amount_paise",
    "owner_clip_sha256", "customer_clip_sha256", "proof_status", "proposal_id", "prev_hash",
)


def canonical_json(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def entry_hash(entry: dict[str, Any]) -> str:
    """Hash exactly the fields the LLD names. A missing optional field hashes as null."""
    body = {k: entry.get(k) for k in HASHED_FIELDS}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_chain(entries: Iterable[dict[str, Any]]) -> tuple[bool, int, int | None]:
    """Recompute every hash in seq order. Returns (ok, entries_checked, first_bad_seq)."""
    prev = GENESIS_HASH
    expected_seq = 1
    count = 0
    for e in entries:
        count += 1
        if e.get("seq") != expected_seq or e.get("prev_hash") != prev or entry_hash(e) != e.get("entry_hash"):
            return False, count, e.get("seq")
        prev = e["entry_hash"]
        expected_seq += 1
    return True, count, None

"""Shop auth for the PWA (Service Contracts section 1): `Authorization: Bearer <shop token>`.

Only the SHA-256 of a token is stored (Firestore `shop_tokens/{sha256}` -> {shop_id}); the
token itself lives in Secret Manager (`shop-token-<shop>`) and in the owner's PWA. Nothing
here logs or returns a token.
"""
from __future__ import annotations

import hashlib
import hmac
import time


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ShopAuth:
    def __init__(self, db, cache_s: float = 300.0):
        self.db = db
        self.cache_s = cache_s
        self._cache: dict[str, tuple[str | None, float]] = {}

    async def shop_for(self, authorization: str | None) -> str | None:
        if not authorization or not authorization.lower().startswith("bearer "):
            return None
        token = authorization[7:].strip()
        if not 20 <= len(token) <= 200:
            return None
        h = token_hash(token)
        hit = self._cache.get(h)
        if hit and hit[1] > time.monotonic():
            return hit[0]
        snap = await self.db.collection("shop_tokens").document(h).get()
        shop = None
        if snap.exists:
            d = snap.to_dict()
            if hmac.compare_digest(d.get("sha256", h), h) and not d.get("revoked"):
                shop = d.get("shop_id")
        self._cache[h] = (shop, time.monotonic() + self.cache_s)
        return shop

    async def register(self, token: str, shop_id: str) -> None:
        """Store the hash only. Used by scripts/make_shop_token.py and tests."""
        h = token_hash(token)
        await self.db.collection("shop_tokens").document(h).set({"sha256": h, "shop_id": shop_id, "revoked": False})


class GeAuth:
    """Gemini Enterprise path (Service Contracts section 1): the agent on Agent Runtime sends a
    Google ID token for its own service account plus `X-GE-User: <email>`. The email maps to one
    shop through the `ge_users/{email}` allow-list; an unknown email is refused. The shop never
    comes from the model."""

    def __init__(self, db, verify, cache_s: float = 300.0):
        self.db = db
        self.verify = verify                    # (authorization header) -> service account email | None
        self.cache_s = cache_s
        self._cache: dict[str, tuple[str | None, float]] = {}

    async def shop_for(self, authorization: str | None, ge_user: str | None) -> tuple[str | None, int]:
        """(shop_id, http status on failure): 401 bad caller, 403 unknown user."""
        if not self.verify or not self.verify(authorization):
            return None, 401
        email = (ge_user or "").strip().lower()
        if not email or "@" not in email or len(email) > 254:
            return None, 403
        hit = self._cache.get(email)
        if hit and hit[1] > time.monotonic():
            return hit[0], (200 if hit[0] else 403)
        snap = await self.db.collection("ge_users").document(email).get()
        shop = (snap.to_dict() or {}).get("shop_id") if snap.exists else None
        self._cache[email] = (shop, time.monotonic() + self.cache_s)
        return shop, (200 if shop else 403)

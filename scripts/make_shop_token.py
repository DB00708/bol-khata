"""Create the PWA bearer token for a shop (Service Contracts section 1). Run once per shop.

The token goes straight into Secret Manager (`shop-token-<shop>`), and only its SHA-256 goes
to Firestore (`shop_tokens/{sha256}`). Nothing is printed, logged or written to disk.
To put it in the PWA, the owner reads it themselves:
  gcloud secrets versions access latest --secret=shop-token-<shop> --configuration=bolkhata

Usage: uv run python scripts/make_shop_token.py [--shop shop_gupta]
"""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.gateway.auth import ShopAuth  # noqa: E402


def store_secret(project: str, name: str, value: str) -> None:
    from google.api_core import exceptions as gexc
    from google.cloud import secretmanager
    sm = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{project}"
    try:
        sm.create_secret(request={"parent": parent, "secret_id": name,
                                  "secret": {"replication": {"automatic": {}}}})
    except gexc.AlreadyExists:
        pass
    sm.add_secret_version(request={"parent": f"{parent}/secrets/{name}", "payload": {"data": value.encode()}})


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", default=os.environ.get("DEMO_SHOP_ID", "shop_gupta"))
    a = ap.parse_args()
    from google.cloud import firestore
    token = secrets.token_urlsafe(32)                       # 256 bits
    store_secret(settings.project, f"shop-token-{a.shop}", token)
    await ShopAuth(firestore.AsyncClient(project=settings.project)).register(token, a.shop)
    print(f"token stored in Secret Manager as shop-token-{a.shop}; hash registered for {a.shop}")


if __name__ == "__main__":
    asyncio.run(main())

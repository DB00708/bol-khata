"""Clip store: audio bytes, content-addressed by SHA-256 (LLD section 1, `clipstore`).

Object name: clips/{shop}/{sha256}.opus (LLD section 4). Upload uses ifGenerationMatch=0:
it succeeds only if no live object has that name; a 412 means the same bytes are
already stored, which is success (HLD decision log). So the upload is idempotent.
The bucket is private (public access prevented); clips are never public.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Protocol

from google.api_core import exceptions as gexc

from app.ledger.hashing import sha256_bytes

ALLOWED_MIME = {"audio/webm", "audio/ogg"}     # Service Contracts section 1
MAX_BYTES = 300 * 1024


@dataclass(frozen=True)
class ClipRef:
    sha256: str
    uri: str
    mime: str
    size: int
    already_stored: bool = False


class ClipError(Exception):
    pass


class InvalidClip(ClipError):
    pass


class ClipUnavailable(ClipError):
    pass


def object_name(shop_id: str, sha: str) -> str:
    return f"clips/{shop_id}/{sha}.opus"


def check_clip(data: bytes, mime: str) -> str:
    base = (mime or "").split(";")[0].strip().lower()
    if base not in ALLOWED_MIME:
        raise InvalidClip(f"mime {base!r}")
    if not data or len(data) > MAX_BYTES:
        raise InvalidClip(f"size {len(data)} bytes")
    magic = MAGIC.get(base)
    if magic and not data.startswith(magic):          # the bytes must be the container the MIME type claims
        raise InvalidClip(f"not {base} data")
    return base


MAGIC = {"audio/ogg": b"OggS", "audio/webm": bytes.fromhex("1a45dfa3")}


class Backend(Protocol):
    def put_if_absent(self, name: str, data: bytes, mime: str) -> bool: ...   # False = already there
    def get(self, name: str) -> bytes | None: ...


class GcsBackend:
    def __init__(self, bucket_name: str, client=None):
        from google.cloud import storage
        self.bucket = (client or storage.Client()).bucket(bucket_name)
        self.bucket_name = bucket_name

    def put_if_absent(self, name: str, data: bytes, mime: str) -> bool:
        try:
            self.bucket.blob(name).upload_from_string(data, content_type=mime, if_generation_match=0)
            return True
        except gexc.PreconditionFailed:
            return False

    def get(self, name: str) -> bytes | None:
        try:
            return self.bucket.blob(name).download_as_bytes()
        except gexc.NotFound:
            return None

    def signed_url(self, name: str, ttl_s: int = 300) -> str | None:
        """V4 signed GET URL. On Cloud Run the runtime service account signs through IAM
        signBlob (service_account_email + access_token), so it needs
        roles/iam.serviceAccountTokenCreator on itself. No key file."""
        import datetime as _dt
        import google.auth
        import google.auth.transport.requests
        blob = self.bucket.blob(name)
        if not blob.exists():
            return None
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(google.auth.transport.requests.Request())
        from google.oauth2 import service_account
        kwargs = {} if isinstance(creds, service_account.Credentials) else {
            "service_account_email": creds.service_account_email, "access_token": creds.token}
        return blob.generate_signed_url(version="v4", expiration=_dt.timedelta(seconds=ttl_s), method="GET", **kwargs)


class MemoryBackend:
    """Test double with the same precondition behaviour."""

    def __init__(self, bucket_name: str = "test-bucket"):
        self.bucket_name = bucket_name
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put_if_absent(self, name: str, data: bytes, mime: str) -> bool:
        if name in self.objects:
            return False
        self.objects[name] = (data, mime)
        return True

    def get(self, name: str) -> bytes | None:
        o = self.objects.get(name)
        return o[0] if o else None

    def signed_url(self, name: str, ttl_s: int = 300) -> str | None:
        return f"https://storage.test/{self.bucket_name}/{name}?ttl={ttl_s}" if name in self.objects else None


class ClipStore:
    def __init__(self, backend: Backend):
        self.backend = backend

    async def put(self, shop_id: str, data: bytes, mime: str) -> ClipRef:
        base = check_clip(data, mime)
        sha = sha256_bytes(data)
        name = object_name(shop_id, sha)
        try:
            created = await asyncio.to_thread(self.backend.put_if_absent, name, data, base)
        except (gexc.ServiceUnavailable, gexc.InternalServerError, gexc.TooManyRequests,
                gexc.DeadlineExceeded, ConnectionError, OSError) as e:
            raise ClipUnavailable(type(e).__name__) from e
        return ClipRef(sha, f"gs://{self.backend.bucket_name}/{name}", base, len(data), not created)

    async def get(self, shop_id: str, sha: str) -> bytes | None:
        """Same shop only: the shop id is part of the object name."""
        return await asyncio.to_thread(self.backend.get, object_name(shop_id, sha))

    async def signed_url(self, shop_id: str, sha: str, ttl_s: int = 300) -> str | None:
        """Same shop only (the shop id is part of the object name). None = no such clip."""
        if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            return None
        return await asyncio.to_thread(self.backend.signed_url, object_name(shop_id, sha), ttl_s)

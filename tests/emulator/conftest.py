"""Firestore emulator fixtures.

If FIRESTORE_EMULATOR_HOST is set, the tests use that emulator. Otherwise they start
one on 127.0.0.1:8089 and shut it down at the end (docs: POST HOST:PORT/shutdown).
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from google.cloud import firestore

HOST = "127.0.0.1:8089"


def _port_open(hostport: str) -> bool:
    host, port = hostport.split(":")
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((host, int(port))) == 0


@pytest.fixture(scope="session", autouse=True)
def emulator():
    if os.environ.get("FIRESTORE_EMULATOR_HOST"):
        yield os.environ["FIRESTORE_EMULATOR_HOST"]
        return
    proc = None
    if not _port_open(HOST):
        gcloud = (shutil.which("gcloud.cmd") if os.name == "nt" else None) or shutil.which("gcloud")
        if not gcloud:
            pytest.skip("gcloud not found; set FIRESTORE_EMULATOR_HOST")
        proc = subprocess.Popen([gcloud, "emulators", "firestore", "start", f"--host-port={HOST}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 60
        while not _port_open(HOST):
            if time.time() > deadline:
                proc.kill()
                pytest.fail("Firestore emulator did not start in 60 s")
            time.sleep(0.5)
    os.environ["FIRESTORE_EMULATOR_HOST"] = HOST
    yield HOST
    if proc is not None:
        try:
            httpx.post(f"http://{HOST}/shutdown", timeout=5)
        except httpx.HTTPError:
            pass
        proc.kill()


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds: float):
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(emulator):
    return firestore.AsyncClient(project="demo-bolkhata-test")


@pytest.fixture
async def shop(db):
    """A fresh shop per test, seeded with the Recording Script customers."""
    from scripts.seed_shop import seed
    shop_id = f"shop_t_{uuid.uuid4().hex[:8]}"
    await seed(db, shop_id, reset=True)
    return shop_id

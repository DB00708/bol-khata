"""Read-only: status of the WhatsApp templates (GET /{WABA_ID}/message_templates).

Prints only name, language, category, status, rejected_reason. The token is read from Secret
Manager in this process and never printed. Sends nothing.
Usage: uv run python scripts/template_status.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import httpx  # noqa: E402

from app.config import settings  # noqa: E402
from app.notifier.whatsapp import GRAPH, secret_reader  # noqa: E402


async def main() -> None:
    token = await secret_reader(settings.project)(settings.secret_wa_token)
    if not token:
        raise SystemExit("wa-token not found")
    waba = os.environ["WA_WABA_ID"]
    async with httpx.AsyncClient(timeout=15) as c:
        for name in (settings.wa_template_reminder, settings.wa_template_receipt):
            r = await c.get(f"{GRAPH}/{settings.wa_graph_version}/{waba}/message_templates",
                            params={"name": name, "fields": "name,language,category,status,rejected_reason"},
                            headers={"Authorization": f"Bearer {token}"})
            if r.status_code != 200:
                err = r.json().get("error", {})
                print(name, "HTTP", r.status_code, "code", err.get("code"), err.get("message", "")[:120])
                continue
            rows = [t for t in r.json().get("data", []) if t.get("name") == name]
            print(name, rows or "not found")


asyncio.run(main())

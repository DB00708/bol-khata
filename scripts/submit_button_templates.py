"""Submit the two UTILITY templates with buttons, for use outside the 24 h window once approved.

  udhaar_receipt_btn_hi   receipt body + quick replies "Sahi hai" / "Galat hai"
  udhaar_reminder_btn_hi  reminder body + URL button "Pay karein" -> /pay/{{1}}

Shapes from Meta's template components page: BUTTONS with QUICK_REPLY {text} and URL {text, url
with one variable at the end, example}. The token is read from Secret Manager in this process and
never printed. Sends no message. Prints name, id, status only.
Usage: PUBLIC_BASE_URL=https://<service> uv run python scripts/submit_button_templates.py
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

TEMPLATES = [
    {"name": "udhaar_receipt_btn_hi", "category": "UTILITY", "language": settings.wa_template_lang, "components": [
        {"type": "BODY", "text": "Namaste {{1}} ji, {{2}} mein ₹{{3}} {{4}} likha gaya. Kul baaki ₹{{5}}. Hash {{6}}. "
                 "Entry sahi hai to 'Sahi hai' dabayein, galat ho to 'Galat hai' dabayein. Dhanyavaad.",
         "example": {"body_text": [["Ramesh Sharma", "Gupta Kirana", "200", "atta udhaar", "1,450", "3f9a1c2b7d4e"]]}},
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Sahi hai"},
                                        {"type": "QUICK_REPLY", "text": "Galat hai"}]}]},
    {"name": "udhaar_reminder_btn_hi", "category": "UTILITY", "language": settings.wa_template_lang, "components": [
        {"type": "BODY", "text": "Namaste {{1}} ji, {{2}} mein aapka ₹{{3}} baaki hai. Neeche ke button se UPI se de sakte hain.",
         "example": {"body_text": [["Ramesh Sharma", "Gupta Kirana", "1,450"]]}},
        {"type": "BUTTONS", "buttons": [{"type": "URL", "text": "Pay karein",
                                         "url": f"{settings.public_base_url.rstrip('/')}/pay/{{{{1}}}}",
                                         "example": ["AbCdEf123456"]}]}]},
]


async def main() -> None:
    if not settings.public_base_url.startswith("https://"):
        raise SystemExit("set PUBLIC_BASE_URL to the live https URL first")
    token = await secret_reader(settings.project)(settings.secret_wa_token)
    if not token:
        raise SystemExit("wa-token not found")
    waba = os.environ["WA_WABA_ID"]
    async with httpx.AsyncClient(timeout=20) as c:
        for t in [t for t in TEMPLATES if not sys.argv[1:] or t["name"] in sys.argv[1:]]:
            r = await c.post(f"{GRAPH}/{settings.wa_graph_version}/{waba}/message_templates", json=t,
                             headers={"Authorization": f"Bearer {token}"})
            j = r.json()
            if r.status_code != 200:
                err = j.get("error", {})
                print(t["name"], "HTTP", r.status_code, "code", err.get("code"),
                      (err.get("error_user_msg") or err.get("message", ""))[:160])
                continue
            print(t["name"], "id", j.get("id"), "status", j.get("status"), "category", j.get("category"))


if __name__ == "__main__":
    asyncio.run(main())

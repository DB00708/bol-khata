"""Settings from environment variables (.env locally, Cloud Run env in production).

Secrets are never read from here: only their Secret Manager names.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines, existing env wins."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _flag(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class Settings:
    project: str = field(default_factory=lambda: _env("GCP_PROJECT_ID", "bolkhata-demo"))
    region: str = field(default_factory=lambda: _env("GCP_REGION", "asia-south1"))
    clips_bucket: str = field(default_factory=lambda: _env("CLIPS_BUCKET", "bolkhata-demo-clips"))
    tasks_queue: str = field(default_factory=lambda: _env("TASKS_QUEUE", "reminders"))
    tasks_location: str = field(default_factory=lambda: _env("TASKS_LOCATION", "asia-south1"))

    model_owner: str = field(default_factory=lambda: _env("MODEL_OWNER", "gemini-3.5-flash-lite"))
    model_owner_thinking: str = field(default_factory=lambda: _env("MODEL_OWNER_THINKING", "LOW"))
    model_verifier: str = field(default_factory=lambda: _env("MODEL_VERIFIER", "gemini-3.5-flash-lite"))
    model_verifier_thinking: str = field(default_factory=lambda: _env("MODEL_VERIFIER_THINKING", "MINIMAL"))
    model_fallback: str = field(default_factory=lambda: _env("MODEL_FALLBACK", "gemini-3.8-flash"))
    model_tts: str = field(default_factory=lambda: _env("MODEL_TTS", "gemini-3.8-flash-lite-tts"))
    prompt_version: str = field(default_factory=lambda: _env("PROMPT_VERSION", "v1"))

    # Ledger guard (Open Questions 15) and deadlines (HLD section 8)
    max_entry_inr: int = field(default_factory=lambda: int(_env("MAX_ENTRY_INR", "10000")))
    proposal_ttl_s: int = field(default_factory=lambda: int(_env("PROPOSAL_TTL_SECONDS", "120")))
    deadline_propose_ms: int = field(default_factory=lambda: int(_env("DEADLINE_PROPOSE_MS", "4000")))
    deadline_confirm_ms: int = field(default_factory=lambda: int(_env("DEADLINE_CONFIRM_MS", "3000")))
    # D15: no confidence threshold. Model confidence is logged, never used as a guard.
    max_confirm_attempts: int = 2          # LLD section 5: UNCLEAR / mismatch retries
    verifier_max_output_tokens: int = 160  # Decision Log D9 (approved 4 Dec): 64 truncated the JSON
    hedge_after_s: float = field(default_factory=lambda: float(_env("HEDGE_AFTER_S", "1.4")))   # D11
    # D19: the owner-turn hedge is a diverse duplicate (same model, MINIMAL thinking), chosen 5 Dec
    hedge_model: str = field(default_factory=lambda: _env("HEDGE_MODEL", ""))          # "" = model_owner
    hedge_thinking: str = field(default_factory=lambda: _env("HEDGE_THINKING", "MINIMAL"))
    tts_budget_s: float = field(default_factory=lambda: float(_env("TTS_BUDGET_S", "0.8")))     # D12
    tts_voice: str = field(default_factory=lambda: _env("TTS_VOICE", "Kore"))
    reminder_after_days: int = 7           # HLD running example: reminder due in 7 days
    receipt_lease_s: int = 10              # LLD section 6, step 1

    # Notifier (Service Contracts section 6). Secrets: only their Secret Manager names.
    wa_graph_version: str = field(default_factory=lambda: _env("WA_GRAPH_VERSION", "v25.0"))
    wa_phone_number_id: str = field(default_factory=lambda: _env("WA_PHONE_NUMBER_ID", ""))
    wa_template_reminder: str = field(default_factory=lambda: _env("WA_TEMPLATE_REMINDER", "udhaar_reminder_hi"))
    wa_template_receipt: str = field(default_factory=lambda: _env("WA_TEMPLATE_RECEIPT", "udhaar_receipt_hi"))
    wa_template_lang: str = field(default_factory=lambda: _env("WA_TEMPLATE_LANG", "hi"))
    secret_wa_token: str = field(default_factory=lambda: _env("SECRET_WA_TOKEN", "wa-token"))
    secret_wa_app_secret: str = field(default_factory=lambda: _env("SECRET_WA_APP_SECRET", "wa-app-secret"))
    secret_wa_verify_token: str = field(default_factory=lambda: _env("SECRET_WA_VERIFY_TOKEN", "wa-verify-token"))
    upi_vpa: str = field(default_factory=lambda: _env("UPI_VPA", ""))
    upi_payee_name: str = field(default_factory=lambda: _env("UPI_PAYEE_NAME", "Gupta Kirana"))
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL", ""))      # https://<service>.run.app
    tasks_service_account: str = field(default_factory=lambda: _env("TASKS_SERVICE_ACCOUNT", ""))
    ge_agent_service_account: str = field(default_factory=lambda: _env("GE_AGENT_SERVICE_ACCOUNT", ""))
    pay_token_days: int = 7                 # Service Contracts section 1
    proof_token_days: int = 7               # Open Questions 18
    window_hours: int = 24                  # WhatsApp customer service window

    live_mode: bool = field(default_factory=lambda: _flag("LIVE_MODE", False))
    reminders_enabled: bool = field(default_factory=lambda: _flag("REMINDERS_ENABLED", True))
    receipts_enabled: bool = field(default_factory=lambda: _flag("RECEIPTS_ENABLED", True))
    # Master switch for real WhatsApp sends. Off until the owner approves the first send.
    wa_send_enabled: bool = field(default_factory=lambda: _flag("WA_SEND_ENABLED", False))
    demo_pay_amount_inr: int = field(default_factory=lambda: int(_env("DEMO_PAY_AMOUNT_INR", "0") or 0))   # demo phone only
    # Demo knobs (all env, change on deploy with --update-env-vars). Defaults are the real-shop values.
    screenshot_ask_delay_s: int = field(default_factory=lambda: int(_env("SCREENSHOT_ASK_DELAY_S", "90") or 90))
    nudge1_delay_s: int = field(default_factory=lambda: int(_env("NUDGE1_DELAY_S", "7200") or 7200))          # first "send the screenshot" nudge
    nudge2_delay_s: int = field(default_factory=lambda: int(_env("NUDGE2_DELAY_S", "0") or 0))             # 0 = next day 11:00 IST
    recent_link_days: int = field(default_factory=lambda: int(_env("RECENT_LINK_DAYS", "7") or 7))         # a screenshot needs a Pay link this recent
    double_tap_quiet_s: int = field(default_factory=lambda: int(_env("DOUBLE_TAP_QUIET_S", "120") or 120))   # same button again within this: no reply
    inbound_max_attempts: int = field(default_factory=lambda: int(_env("INBOUND_MAX_ATTEMPTS", "3") or 3))
    inbound_stale_s: int = field(default_factory=lambda: int(_env("INBOUND_STALE_S", "300") or 300))         # PROCESSING longer than this is retried
    pwa_poll_ms: int = field(default_factory=lambda: int(_env("PWA_POLL_MS", "5000") or 5000))                # owner app and dashboard refresh
    # The owner verifies every payment screenshot (user decision 6 Dec). True = old auto-accept path.
    auto_accept_payments: bool = field(default_factory=lambda: _flag("AUTO_ACCEPT_PAYMENTS", False))
    owner_name: str = field(default_factory=lambda: _env("OWNER_NAME", "Gupta ji"))   # shop doc owner_name wins
    # DEMO ONLY: this shop's dashboard opens read-only without a token (judges). Payment screenshots and
    # payee / UTR details stay token-only; so does every write. Empty = off.
    demo_public_shop: str = field(default_factory=lambda: _env("DEMO_PUBLIC_SHOP", ""))
    # DEMO ONLY: treat the 24 h window as open for allowlisted numbers even without our own record
    # of an inbound message (used while the Meta webhook is not set). Meta still rejects a send
    # (131047) if its own window is closed. Off by default; never on for real customers.
    wa_assume_window: bool = field(default_factory=lambda: _flag("WA_ASSUME_WINDOW", False))
    # Hard recipient allowlist (comma-separated E.164). Empty = no number may receive a message.
    # Checked in code before any WhatsApp call, independent of the master switch.
    wa_recipient_allowlist: tuple[str, ...] = field(default_factory=lambda: tuple(
        "+" + "".join(ch for ch in x if ch.isdigit()) for x in _env("WA_RECIPIENT_ALLOWLIST", "").split(",")
        if any(ch.isdigit() for ch in x)))


settings = Settings()

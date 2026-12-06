"""Owner turn: one audio clip in, at most one ledger tool executed (LLD section 1, `agent`).

In-process ADK Runner (D14), one InMemorySessionService session per turn, deleted after.
The model step goes through HedgedGemini (hedge the call, never the tool). The customer
list of the session's shop goes into the instruction; shop_id goes into session state.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.adk import Agent, Runner
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.sessions import InMemorySessionService
from google.genai import types

from app.agent.model import TURN, HedgedGemini, TurnFailed
from app.agent.tools import PWA_TOOLS
from app.config import Settings, settings as default_settings

PROMPT = (Path(__file__).resolve().parent.parent.parent / "prompts" / "owner.md").read_text(encoding="utf-8")
APP_NAME = "bolkhata"


@dataclass
class Turn:
    shop_id: str
    op_id: str
    request_id: str
    deadline: float                      # time.monotonic() based
    owner_sha256: str
    ledger: Any
    upload: "asyncio.Task | None" = None
    audio_seconds: float = 0.0
    customers: dict[str, dict] = field(default_factory=dict)
    model_steps: int = 0
    model_used: str = ""
    tool_runs: int = 0
    tool_name: str | None = None
    tool_args: dict | None = None
    outcome: dict | None = None
    failure: Any = None                  # an llm result type when the model step failed
    text: str = ""                       # model text when no tool was called (logged, never spoken)
    notifier: Any = None                 # app.notifier.service.Notifier (send_proof)
    warmup: bool = False                 # True: HedgedGemini answers "ok" without calling the model
    hops: dict[str, int] = field(default_factory=dict)   # ms, for timings_ms
    t0: float = field(default_factory=time.monotonic)

    async def wait_upload(self):
        if self.upload is None:
            return None
        try:
            return await asyncio.shield(self.upload)
        except Exception as e:           # noqa: BLE001  (the caller maps it to 503)
            return e


def customer_list(customers: dict[str, dict], limit: int = 100) -> str:
    rows = []
    for cid, c in list(customers.items())[:limit]:
        nick = ", ".join(c.get("nicknames") or [])
        rows.append(f"{cid} | {c.get('name', '')} | {nick}")
    return "\n".join(rows)


def _instruction(ctx: ReadonlyContext) -> str:
    return PROMPT.replace("{customer_list}", ctx.state.get("customer_list", ""))


class OwnerAgent:
    def __init__(self, client, cfg: Settings = default_settings, tools: list | None = None):
        self.cfg = cfg
        self.model = HedgedGemini(model=cfg.model_owner, client=client, fallback_model=cfg.model_fallback,
                                  hedge_after_s=cfg.hedge_after_s, prompt_version=cfg.prompt_version,
                                  hedge_model=cfg.hedge_model or None, hedge_thinking=cfg.hedge_thinking or None)
        self.agent = Agent(
            name="bol_khata_owner", model=self.model, instruction=_instruction,
            tools=tools or PWA_TOOLS,
            generate_content_config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_level=cfg.model_owner_thinking),
                max_output_tokens=256))
        self.sessions = InMemorySessionService()
        self.runner = Runner(app_name=APP_NAME, agent=self.agent, session_service=self.sessions)

    async def warm_up(self) -> int:
        """Run one turn through the ADK pipeline without a model call. A cold process spent
        ~650 ms in ADK before the first model call (measured 5 Dec), which ate the D11 hedge
        window on the first owner turn. Returns the warm-up time in ms."""
        class _NoLedger:
            async def customers(self, shop_id):
                return {}
        t = time.monotonic()
        turn = Turn(shop_id="warmup", op_id="warmup", request_id="warmup", deadline=time.monotonic() + 10,
                    owner_sha256="", ledger=_NoLedger(), warmup=True)
        await self.run(turn, b"OggS", "audio/ogg")
        return int((time.monotonic() - t) * 1000)

    async def run(self, turn: Turn, audio: bytes, mime: str) -> Turn:
        s = time.monotonic()
        if not turn.customers:
            turn.customers = await turn.ledger.customers(turn.shop_id)
        turn.hops["customers"] = int((time.monotonic() - s) * 1000)
        sid = f"t_{uuid.uuid4().hex[:12]}"
        await self.sessions.create_session(app_name=APP_NAME, user_id=turn.shop_id, session_id=sid,
                                           state={"shop_id": turn.shop_id,
                                                  "customer_list": customer_list(turn.customers)})
        msg = types.Content(role="user", parts=[types.Part.from_bytes(data=audio, mime_type=mime)])
        token = TURN.set(turn)
        try:
            async for ev in self.runner.run_async(user_id=turn.shop_id, session_id=sid, new_message=msg):
                if ev.content and ev.content.parts and ev.author == self.agent.name:
                    turn.text += "".join(p.text for p in ev.content.parts if getattr(p, "text", None))
        except TurnFailed as e:
            turn.failure = e.result
        except Exception as e:           # noqa: BLE001  ADK may wrap the error
            cause = e.__cause__ or e.__context__
            if isinstance(cause, TurnFailed):
                turn.failure = cause.result
            else:
                raise
        finally:
            TURN.reset(token)
            await self.sessions.delete_session(app_name=APP_NAME, user_id=turn.shop_id, session_id=sid)
        return turn

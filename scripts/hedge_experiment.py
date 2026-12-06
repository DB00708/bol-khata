"""D19 experiment: which hedge cuts the owner-turn tail when slow calls are correlated?

Design (budget-aware, head to head): for each noisy synthetic owner clip, send the primary
call (gemini-3.5-flash-lite, thinking LOW). If it has no answer by HEDGE_AFTER_S (1.4 s),
fire ALL three hedge candidates at that same moment, so they face the same slow period:
  H0 = same model + config (today), HA = 3.5-flash-lite thinking MINIMAL, HB = 3.8-flash thinking LOW.
Every call is cut at the attempt budget (4 s deadline - 0.5 s margin = 3.5 s after the turn start).
For each variant the turn result is the first OK answer of {primary, its hedge}.

Entry accuracy uses the app's own rules: D18 name check on name_heard, D16 item normalization;
intent + customer + amount exact, item after normalization; clarify lines must clarify.
Synthetic clips: a latency/model-choice comparison, not the ship bar.

Usage: uv run python scripts/hedge_experiment.py [--n 80] [--budget-usd 0.05]
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import statistics
import sys
import time
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from google.genai import types  # noqa: E402

from app.agent.owner import OwnerAgent, Turn  # noqa: E402
from app.config import settings  # noqa: E402
from app.ledger.items import items_match  # noqa: E402
from app.ledger.names import resolve  # noqa: E402
from app.llm import fake, prices  # noqa: E402
from app.llm.client import GeminiClient, ListSink, make_genai_client  # noqa: E402
from app.results import Clarify  # noqa: E402
from scripts.seed_shop import CUSTOMERS as SEED  # noqa: E402

CUSTOMERS = {cid: {"name": n, "say_name": s, "nicknames": k} for cid, n, s, k in SEED}
HEDGE_AFTER = settings.hedge_after_s
BUDGET_S = settings.deadline_propose_ms / 1000 - 0.5
USD_INR = 93.0


async def captured_request() -> tuple[list[types.Content], types.GenerateContentConfig]:
    """The exact request ADK builds for an owner turn (system prompt, tool declarations, config)."""
    class _L:
        async def customers(self, shop):
            return CUSTOMERS
    t = fake.FakeTransport(fake.ok_text("x"))
    agent = OwnerAgent(GeminiClient(t, ListSink()))
    await agent.run(Turn("shop", "op", "r", time.monotonic() + 5, "", _L()), b"OggS", "audio/ogg")
    _, contents, cfg = t.calls[0]
    return contents, cfg


def with_thinking(cfg: types.GenerateContentConfig, level: str) -> types.GenerateContentConfig:
    c = cfg.model_copy(deep=True)
    c.thinking_config = types.ThinkingConfig(thinking_level=level)
    c.http_options = None
    return c


def score(row: dict, resp) -> tuple[bool, str]:
    """Returns (right, what the app would do)."""
    fc = None
    try:
        parts = resp.candidates[0].content.parts or []
        calls = [p.function_call for p in parts if p.function_call]
        fc = calls[0] if len(calls) == 1 else None
        if len(calls) > 1:
            return False, "two_tools"
    except (AttributeError, IndexError, TypeError):
        return False, "no_candidate"
    intent = row["intent"]
    if fc is None:
        return intent == "out_of_scope", "no_tool"
    a = dict(fc.args or {})
    if fc.name == "ask_clarification":
        return intent == "clarify", "clarify"
    if fc.name in ("propose_credit", "propose_payment", "get_balance"):
        who = resolve(a.get("name_heard") or "", a.get("customer_ref", ""), CUSTOMERS)
        if isinstance(who, Clarify):
            return intent == "clarify", f"{fc.name}->clarify"
        got_intent = {"propose_credit": "credit", "propose_payment": "payment", "get_balance": "balance"}[fc.name]
        if got_intent != intent or a.get("customer_ref") != row["customer_id"]:
            return False, f"{fc.name} {a.get('customer_ref')}"
        if intent in ("credit", "payment"):
            amt = a.get("amount_inr")
            amt = int(amt) if isinstance(amt, (int, float)) and float(amt).is_integer() else amt
            if str(amt) != row["amount_inr"]:
                return False, f"{fc.name} amount {amt}"
        if intent == "credit" and not items_match(a.get("item"), row["item"]):
            return False, f"item {a.get('item')!r}"
        return True, fc.name
    return False, fc.name


def cost(model: str, resp) -> float:
    um = getattr(resp, "usage_metadata", None)
    if not um:
        return 0.0
    return prices.cost_usd(model, date.today(), input_tokens=um.prompt_token_count or 0,
                           cached_tokens=um.cached_content_token_count or 0,
                           output_tokens=um.candidates_token_count or 0,
                           thinking_tokens=um.thoughts_token_count or 0)


async def timed_call(client, model, contents, cfg, until: float):
    """Returns (latency_s from its own send, response | None, outcome)."""
    t = time.monotonic()
    try:
        r = await asyncio.wait_for(client.aio.models.generate_content(model=model, contents=contents, config=cfg),
                                   timeout=max(0.01, until - t))
        return time.monotonic() - t, r, "ok"
    except asyncio.TimeoutError:
        return time.monotonic() - t, None, "timeout"
    except Exception as e:                                   # noqa: BLE001  429 / 5xx: recorded as an error
        return time.monotonic() - t, None, type(e).__name__


def pick_rows(n: int) -> list[dict]:
    rows = [r for r in csv.DictReader((ROOT / "eval/synthetic/owner_labels.csv").open(encoding="utf-8"))
            if r["noisy"] == "1" and r["holdout"] == "0"]
    by_line: dict[str, list[dict]] = {}
    for r in rows:
        by_line.setdefault(r["script_id"], []).append(r)
    out, i = [], 0
    while len(out) < n and any(by_line.values()):              # round-robin over script lines
        for sid in sorted(by_line):
            if by_line[sid] and len(out) < n:
                out.append(by_line[sid].pop(0))
        i += 1
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=80)
    ap.add_argument("--budget-usd", type=float, default=0.05)
    a = ap.parse_args()
    base_contents, base_cfg = await captured_request()
    primary_cfg = with_thinking(base_cfg, "LOW")
    variants = {
        "H0_same": (settings.model_owner, primary_cfg),
        "HA_lite_minimal": (settings.model_owner, with_thinking(base_cfg, "MINIMAL")),
        "HB_38flash_low": ("gemini-3.8-flash", with_thinking(base_cfg, "LOW")),
    }
    client = make_genai_client(settings.project, "global")
    warm = [types.Content(role="user", parts=[types.Part(text="ok")])]
    for m in {settings.model_owner, "gemini-3.8-flash"}:       # warm both connections; not scored
        await client.aio.models.generate_content(model=m, contents=warm, config=types.GenerateContentConfig(max_output_tokens=8))

    rows = pick_rows(a.n)
    spent, out = 0.0, []
    for i, row in enumerate(rows, 1):
        if spent > a.budget_usd:
            print(f"budget reached at clip {i - 1}: ${spent:.4f}")
            break
        audio = (ROOT / "eval" / row["clip"]).read_bytes()
        contents = [types.Content(role="user", parts=[types.Part.from_bytes(data=audio, mime_type="audio/ogg")])]
        t0 = time.monotonic()
        until = t0 + BUDGET_S
        p_task = asyncio.create_task(timed_call(client, settings.model_owner, contents, primary_cfg, until))
        done, _ = await asyncio.wait({p_task}, timeout=HEDGE_AFTER)
        h_tasks = {}
        if not done:
            for name, (m, c) in variants.items():
                h_tasks[name] = asyncio.create_task(timed_call(client, m, contents, c, until))
        p_lat, p_resp, p_out = await p_task
        spent += cost(settings.model_owner, p_resp) if p_resp else 0
        rec = {"clip": row["clip"], "script_id": row["script_id"], "voice": row["voice"], "noise": row["noise"],
               "intent": row["intent"], "primary_ms": int(p_lat * 1000), "primary_outcome": p_out, "hedged": bool(h_tasks)}
        p_right, p_what = score(row, p_resp) if p_resp else (False, p_out)
        rec["primary_right"], rec["primary_what"] = p_right, p_what
        h_res = {}
        for name, task in h_tasks.items():
            h_lat, h_resp, h_out = await task
            m = variants[name][0]
            spent += cost(m, h_resp) if h_resp else 0
            h_res[name] = (h_lat, h_resp, h_out)
            rec[f"{name}_ms"], rec[f"{name}_outcome"] = int(h_lat * 1000), h_out
            if h_resp:
                rec[f"{name}_right"], rec[f"{name}_what"] = score(row, h_resp)
        for name in variants:                                   # turn outcome per variant
            cands = []
            if p_resp is not None:
                cands.append((p_lat, p_resp, "primary"))
            if name in h_res and h_res[name][1] is not None:
                cands.append((HEDGE_AFTER + h_res[name][0], h_res[name][1], "hedge"))
            if cands:
                lat, resp, who = min(cands, key=lambda c: c[0])
                right, what = score(row, resp)
                rec[f"turn_{name}_ms"], rec[f"turn_{name}_right"], rec[f"turn_{name}_by"] = int(lat * 1000), right, who
            else:
                rec[f"turn_{name}_ms"], rec[f"turn_{name}_right"], rec[f"turn_{name}_by"] = int(BUDGET_S * 1000), False, "timeout"
        out.append(rec)
        tag = "H" if h_tasks else " "
        print(f"{i:3d} {tag} {row['script_id']} {row['noise']:6s} P {rec['primary_ms']:5d} {p_out:8s} "
              + " ".join(f"{n[:2]} {rec.get(f'{n}_ms', '-')}" for n in variants) + f"  ${spent:.4f}")
        await asyncio.sleep(0.3)

    res_dir = ROOT / "eval" / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    path = res_dir / f"{datetime.now():%Y-%m-%d_%H%M}_hedge_experiment.csv"
    keys = sorted({k for r in out for k in r})
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(out)

    def pct(xs, q):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]

    hedged = [r for r in out if r["hedged"]]
    print(f"\nHEDGE EXPERIMENT (synthetic noisy owner clips, {len(out)} turns, {len(hedged)} hedged) - not the ship bar")
    print(f"{'variant':18s} {'p50':>6s} {'p95':>6s} {'max':>6s} {'timeouts':>8s} {'accuracy':>9s} {'hedge wins':>10s} {'hedge acc':>9s}")
    for name in variants:
        lat = [r[f"turn_{name}_ms"] for r in out]
        acc = sum(r[f"turn_{name}_right"] for r in out)
        to = sum(r[f"turn_{name}_by"] == "timeout" for r in out)
        wins = sum(r[f"turn_{name}_by"] == "hedge" for r in out)
        hacc = [r.get(f"{name}_right") for r in hedged if f"{name}_right" in r]
        print(f"{name:18s} {statistics.median(lat):6.0f} {pct(lat, .95):6d} {max(lat):6d} {to:8d} "
              f"{acc:4d}/{len(out):<4d} {wins:10d} {sum(hacc):4d}/{len(hacc):<4d}")
    p_lat = [r["primary_ms"] for r in out if r["primary_outcome"] == "ok"]
    print(f"primary alone: p50 {statistics.median(p_lat):.0f} ms, OK {len(p_lat)}/{len(out)}, "
          f"accuracy {sum(r['primary_right'] for r in out)}/{len(out)}")
    print(f"cost ${spent:.4f} = ₹{spent * USD_INR:.2f}   results: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())

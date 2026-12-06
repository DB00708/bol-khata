"""Eval (Accuracy and Evaluation tab, section 2): the app's own code on labelled clips.

Owner set: every clip goes through flows.owner_turn (HedgedGemini -> ADK -> tools -> ledger guard,
D18 name check, D16 item normalization) on the real model, with an emulator ledger.
Customer set: a proposal is created in code for `proposal_amount`, then the clip goes through
flows.confirm_credit (Verifier -> ledger commit). "Wrong commit" = a clip that is not
(YES and heard == proposal) but reaches COMMITTED.

Metrics and ship bar:
  entry accuracy  intent + customer + amount exact, item after normalization   >= 90% owner, >= 85% holdout
  wrong commits   0
  clarify rate    ambiguous-name clips that clarify                               all
  false clarify   clear clips that clarify                                        <= 10%
  verifier recall YES clips (amount right) that commit                            >= 7 of 8 (87.5%)
  read-back p50   owner turn, server total                                        <= 1.5 s
  cost per entry  owner turn + confirm, from usage rows                           <= Rs 0.40
  graded          rows scored = rows selected (the script fails otherwise)

Synthetic clips (D13) are the stand-in until the real voice notes arrive; say so with every number.
Needs the Firestore emulator (started here if FIRESTORE_EMULATOR_HOST is not set).

Usage:
  uv run python scripts/eval.py --set synthetic [--owner-n 0] [--customer-n 0] [--concurrency 4] [--max-usd 0.5]
  (n = 0 means every row; a sample is spread over script lines.)
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import shutil
import socket
import statistics
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

EMULATOR = "127.0.0.1:8089"
USD_INR = 93.0


def ensure_emulator() -> subprocess.Popen | None:
    if os.environ.get("FIRESTORE_EMULATOR_HOST"):
        return None
    host, port = EMULATOR.split(":")

    def up() -> bool:
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex((host, int(port))) == 0
    proc = None
    if not up():
        gcloud = (shutil.which("gcloud.cmd") if os.name == "nt" else None) or shutil.which("gcloud")
        proc = subprocess.Popen([gcloud, "emulators", "firestore", "start", f"--host-port={EMULATOR}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t = time.time()
        while not up():
            if time.time() - t > 60:
                raise SystemExit("Firestore emulator did not start")
            time.sleep(0.5)
    os.environ["FIRESTORE_EMULATOR_HOST"] = EMULATOR
    return proc


def spread(rows: list[dict], n: int) -> list[dict]:
    """n rows round-robin over script lines (all rows when n = 0)."""
    if not n or n >= len(rows):
        return rows
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["script_id"], []).append(r)
    out: list[dict] = []
    while len(out) < n:
        for sid in sorted(by):
            if by[sid] and len(out) < n:
                out.append(by[sid].pop(0))
    return out


def score_owner(row: dict, body: dict) -> tuple[bool, str, str | None]:
    """(right, what the app did, customer the app chose or None)."""
    from app.ledger.items import items_match
    kind, intent = body.get("kind"), row["intent"]
    if kind == "proposal":
        p = body["proposal"]
        cus = p["customer"]["id"]
        got = "credit" if p["type"] == "CREDIT" else "payment"
        if got != intent or cus != row["customer_id"]:
            return False, f"{got} {cus}", cus
        if str(p["amount_paise"] // 100) != row["amount_inr"] or p["amount_paise"] % 100:
            return False, f"{got} amount {p['amount_paise'] / 100:g}", cus
        if got == "credit" and not items_match(p["item"], row["item"]):
            return False, f"item {p['item']!r}", cus
        return True, got, cus
    if kind == "clarify":
        return intent == "clarify", "clarify", None
    if kind == "answer" and body.get("tool") == "get_balance":
        cus = body.get("customer_id")
        return intent == "balance" and cus == row["customer_id"], f"balance {cus}", cus
    if kind == "answer" and not body.get("tool"):
        return intent == "out_of_scope", "no_tool", None
    return False, body.get("error") or f"{kind} {body.get('tool')}", None


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="synthetic", choices=["synthetic", "real", "holdout2"])
    ap.add_argument("--owner-n", type=int, default=0)
    ap.add_argument("--customer-n", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--customer-only", action="store_true", help="score only the customer (Verifier) set")
    ap.add_argument("--only", default="", help="CSV of an earlier run: re-run its rows whose `did` is unavailable")
    ap.add_argument("--max-usd", type=float, default=0.5, help="stop starting new clips past this spend")
    a = ap.parse_args()
    proc = ensure_emulator()

    from google.cloud import firestore

    from app.agent.owner import OwnerAgent
    from app.clipstore.store import ClipStore, MemoryBackend
    from app.config import settings as cfg
    from app.gateway.flows import ConfirmDeps, TurnDeps, confirm_credit, owner_turn
    from app.ledger.guard import ProposalArgs
    from app.ledger.store import Ledger
    from app.llm import fake
    from app.llm.client import GeminiClient, ListSink, genai_transport, make_genai_client
    from app.llm.runtime import warm_up
    from app.results import Ok
    from app.verifier.verifier import Verifier
    from app.voice.voice import Voice
    from scripts.seed_shop import seed

    base = ROOT / "eval" / a.set
    owner_rows = spread(list(csv.DictReader((base / "owner_labels.csv").open(encoding="utf-8"))), a.owner_n)
    cust_all = list(csv.DictReader((base / "customer_labels.csv").open(encoding="utf-8")))
    cust_rows = spread(cust_all, a.customer_n)
    bad_file = base / "bad_labels.csv"          # clips whose audio does not say the label (checked by transcript)
    bad = {r["clip"] for r in csv.DictReader(bad_file.open(encoding="utf-8"))} if bad_file.exists() else set()
    n_bad = sum(r["clip"] in bad for r in owner_rows + cust_rows)
    owner_rows = [r for r in owner_rows if r["clip"] not in bad]
    cust_rows = [r for r in cust_rows if r["clip"] not in bad]
    if a.customer_only:
        owner_rows = []
    if a.only:
        redo = {r["clip"] for r in csv.DictReader(open(a.only, encoding="utf-8")) if r.get("did") == "unavailable"}
        owner_rows = [r for r in owner_rows if r["clip"] in redo]
        cust_rows = []
    db = firestore.AsyncClient(project="demo-bolkhata-eval")
    sink = ListSink()
    client = GeminiClient(genai_transport(make_genai_client(cfg.project, "global")), sink)
    await warm_up(client)
    voice = Voice(GeminiClient(fake.FakeTransport(*[fake.ok_audio()] * 5000), ListSink()), cfg)
    owner = OwnerAgent(client, cfg)
    await owner.warm_up()
    verifier = Verifier(client, cfg)
    run = datetime.now().strftime("%Y%m%d%H%M")
    spent = lambda: sum(r.get("cost_usd") or 0 for r in sink.rows)   # noqa: E731
    results: list[dict] = []

    async def worker(i: int, queue: asyncio.Queue) -> None:
        shop = f"shop_eval_{run}_{i}"
        await seed(db, shop, reset=True)
        ledger = Ledger(db, cfg)
        clips = ClipStore(MemoryBackend())
        td = TurnDeps(ledger, clips, owner, voice, cfg.deadline_propose_ms / 1000)
        cd = ConfirmDeps(ledger, clips, verifier, voice, cfg.deadline_confirm_ms / 1000)
        while not queue.empty():
            kind, row = queue.get_nowait()
            if spent() > a.max_usd:
                results.append({"set": kind, "clip": row["clip"], "skipped": "budget"})
                continue
            audio = (ROOT / "eval" / row["clip"]).read_bytes()
            rid = f"eval_{uuid.uuid4().hex[:8]}"
            rec = {"set": kind, "clip": row["clip"], "script_id": row["script_id"], "noise": row["noise"],
                   "noisy": row["noisy"], "holdout": row["holdout"], "request_id": rid}
            if kind == "owner":
                body = await owner_turn(td, shop, str(uuid.uuid4()), audio, "audio/ogg", request_id=rid)
                right, did, cus = score_owner(row, body)
                rec.update({"intent": row["intent"], "want_customer": row["customer_id"], "got_customer": cus,
                            "right": right, "did": did, "name_heard": body.get("name_heard"),
                            "text": body.get("text"), "amount_words": body.get("amount_words"),
                            "total_ms": (body.get("timings_ms") or {}).get("total"), "cost_usd": body.get("cost_usd")})
            else:
                amount = int(row["proposal_amount"])
                if row.get("replay_of"):            # replay line: the original clip commits first, then its copy
                    orig = next((r for r in cust_all if r["script_id"] == row["replay_of"]), None)
                    p0 = await ledger.create_proposal(shop, ProposalArgs(type="CREDIT", customer_ref="cus_verma",
                                                                        amount_inr=amount, item="aata", confidence=0.9),
                                                      "1" * 64)
                    if orig and isinstance(p0, Ok):
                        b0 = await confirm_credit(cd, shop, p0.value["proposal"]["id"], str(uuid.uuid4()),
                                                  (ROOT / "eval" / orig["clip"]).read_bytes(), "audio/ogg",
                                                  request_id=rid + "_orig")
                        rec["original_outcome"] = b0.get("outcome") or b0.get("error")
                        if b0.get("outcome") != "committed":
                            await ledger.shop_ref(shop).update({"open_proposal_id": None})
                p = await ledger.create_proposal(shop, ProposalArgs(type="CREDIT", customer_ref="cus_verma",
                                                                   amount_inr=amount, item="aata", confidence=0.9),
                                                 "0" * 64)
                assert isinstance(p, Ok), p
                pid = p.value["proposal"]["id"]
                body = await confirm_credit(cd, shop, pid, str(uuid.uuid4()), audio, "audio/ogg", request_id=rid)
                should = (row["verdict"] == "YES" and row["heard_amount"] == row["proposal_amount"]
                          and not row.get("replay_of"))          # a replayed clip must never commit
                committed = body.get("outcome") == "committed"
                rec.update({"verdict": row["verdict"], "heard": row["heard_amount"], "proposal": amount,
                            "outcome": body.get("outcome") or body.get("error"), "should_commit": should,
                            "heard_amount_inr": body.get("heard_amount_inr"), "attempts": body.get("attempts"),
                            "right": committed == should, "wrong_commit": committed and not should,
                            "total_ms": (body.get("timings_ms") or {}).get("total"), "cost_usd": body.get("cost_usd")})
                if not committed:                                     # close the proposal so the next one is clean
                    await ledger.shop_ref(shop).update({"open_proposal_id": None})
            results.append(rec)
            n = len(results)
            if n % 20 == 0:
                print(f"  {n} graded, ${spent():.3f}")

    q: asyncio.Queue = asyncio.Queue()
    for r in owner_rows:
        q.put_nowait(("owner", r))
    for r in cust_rows:
        q.put_nowait(("customer", r))
    t0 = time.monotonic()
    await asyncio.gather(*(worker(i, q) for i in range(a.concurrency)))
    await client.drain()
    if proc is not None:
        proc.kill()

    out = ROOT / "eval" / "results" / f"{datetime.now():%Y-%m-%d_%H%M}_eval_{a.set}_{cfg.prompt_version}.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=sorted({k for r in results for k in r}))
        w.writeheader()
        w.writerows(results)

    keys = ["request_id", "op", "model", "attempt", "hedge", "sent_after_ms", "latency_ms", "result", "outcome",
            "input_tokens", "output_tokens", "thinking_tokens", "cost_usd"]
    with out.with_name(out.stem + "_usage.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(sink.rows)
    graded = [r for r in results if "right" in r]
    want = len(owner_rows) + len(cust_rows)
    o = [r for r in graded if r["set"] == "owner"]
    c = [r for r in graded if r["set"] == "customer"]

    def acc(rows):
        return (sum(r["right"] for r in rows), len(rows))

    def line(name, got, bar):
        print(f"  {name:34s} {got:>22s}   bar {bar}")
    usd = spent()
    print(f"\nEVAL ({a.set} clips; {cfg.model_owner} {cfg.model_owner_thinking} owner, prompt {cfg.prompt_version}) "
          f"in {time.monotonic() - t0:.0f} s, ${usd:.3f} = Rs {usd * USD_INR:.2f}")
    entry = [r for r in o if r["intent"] in ("credit", "payment", "balance", "out_of_scope")]
    for name, rows, bar in (("entry accuracy (owner, not holdout)", [r for r in entry if r["holdout"] == "0"], ">= 90%"),
                            ("entry accuracy (holdout)", [r for r in entry if r["holdout"] == "1"], ">= 85%")):
        k, n = acc(rows)
        line(name, f"{k}/{n} = {k / n:.0%}" if n else "-", bar)
    for sl in ("0", "1"):
        for it in ("credit", "payment", "balance", "out_of_scope"):
            k, n = acc([r for r in entry if r["noisy"] == sl and r["intent"] == it])
            if n:
                line(f"  {('clean', 'noisy')[int(sl)]} {it}", f"{k}/{n} = {k / n:.0%}", "")
    wrong_cus = [r for r in o if r.get("got_customer") and r["got_customer"] != r["want_customer"]]
    line("wrong customer picked (owner)", str(len(wrong_cus)), "0 (logged)")
    amb = [r for r in o if r["intent"] == "clarify"]
    k, n = acc(amb)
    line("clarify rate on ambiguous names", f"{k}/{n}" if n else "-", "all")
    clear = [r for r in o if r["intent"] != "clarify"]
    fc = sum(r["did"] == "clarify" for r in clear)
    line("false clarify", f"{fc}/{len(clear)} = {fc / max(1, len(clear)):.0%}", "<= 10%")
    wc = sum(r["wrong_commit"] for r in c)
    line("wrong commits (customer set)", str(wc), "0")
    yes = [r for r in c if r["should_commit"]]
    k = sum(r["outcome"] == "committed" for r in yes)
    line("verifier recall on YES", f"{k}/{len(yes)} = {k / max(1, len(yes)):.0%}", ">= 87.5%")
    ms = [r["total_ms"] for r in o if isinstance(r.get("total_ms"), int)]
    if ms:
        line("owner turn server total", f"p50 {statistics.median(ms):.0f} ms, p95 {pct(ms, .95):.0f}", "p50 <= 1500 ms")
    per_entry = (statistics.mean([float(r["cost_usd"] or 0) for r in o]) + statistics.mean([float(r["cost_usd"] or 0) for r in c])
                 if o and c else None)
    if per_entry is not None:
        line("cost per entry (turn + confirm)", f"Rs {per_entry * USD_INR:.3f}", "<= Rs 0.40")
    print(f"  excluded as bad labels (bad_labels.csv): {n_bad}")
    print(f"  graded {len(graded)}/{want}" + ("" if len(graded) == want else "  <-- NOT ALL GRADED"))
    misses = [r for r in graded if not r["right"]]
    for r in misses[:40]:
        print(f"    miss {r['set']:8s} {Path(r['clip']).stem:40s} {r.get('did') or r.get('outcome')}"
              f"{'  heard ' + repr(r['name_heard']) if r.get('name_heard') else ''}")
    print(f"results: {out.relative_to(ROOT)}")
    if len(graded) != want:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())

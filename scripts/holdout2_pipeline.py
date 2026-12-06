"""Holdout 2 pipeline: eval/raw/holdout2.* -> clips -> labels -> eval -> README row + impact card.

Does nothing (exit 0) if no recording is there yet. No prompt or code is tuned on this set.

1. Split at pauses (split_voice_notes grid). If the piece count is not 12, align by transcript instead
   (align_voice_notes: transcribe pieces, match them to the script lines in order). A line that cannot be
   aligned (similarity < 0.5) stops the run and is listed; nothing is guessed.
2. Clips -> eval/holdout2/clips (git-ignored audio) and gs://bolkhata-demo-clips/eval/holdout2/ (private).
3. scripts/eval.py --set holdout2, then the metrics are read from its results CSV.
4. README: the "Real set, holdout 2" row is filled. docs/holdout2_result.json is written; the impact card
   script reads it and shows the fresh-holdout accuracy. The card is re-rendered.

Usage:  uv run python scripts/holdout2_pipeline.py [--force]
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scripts.align_voice_notes import align, pieces, transcribe_all  # noqa: E402
from scripts.split_voice_notes import GRID, cut, duration, speech_segments  # noqa: E402

LINES = ROOT / "eval" / "holdout2_lines.csv"
OUT = ROOT / "eval" / "holdout2"
RESULT = ROOT / "docs" / "holdout2_result.json"
MARK = "| Real set, holdout 2"


def segments_for(src: Path, n: int) -> tuple[list[tuple[float, float]], str]:
    total = duration(src)
    for db, d in GRID:
        segs = speech_segments(src, db, d, total)
        if len(segs) == n:
            return segs, f"pauses ({db} dB / {d} s)"
    segs = pieces(src)
    files = []
    tmp = OUT / "pieces"
    tmp.mkdir(parents=True, exist_ok=True)
    for k, (s, e) in enumerate(segs):
        f = tmp / f"p{k:03d}.ogg"
        cut(src, f, s, e, total)
        files.append(f)
    return segs, "transcript"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="re-run even if a result exists")
    a = ap.parse_args()
    src = next(iter(sorted((ROOT / "eval" / "raw").glob("holdout2.*"))), None)
    if src is None:
        print("no eval/raw/holdout2.* yet: nothing to do (README keeps the before-fix real-set numbers)")
        return
    if RESULT.exists() and not a.force:
        print(f"already scored: {RESULT.relative_to(ROOT)} (use --force to re-run)")
        return
    lines = list(csv.DictReader(LINES.open(encoding="utf-8")))
    (OUT / "clips").mkdir(parents=True, exist_ok=True)
    total = duration(src)
    segs, how = segments_for(src, len(lines))
    spans: list[tuple[float, float] | None]
    if how.startswith("pauses"):
        spans = list(segs)
    else:
        files = sorted((OUT / "pieces").glob("p*.ogg"))
        texts = asyncio.run(transcribe_all(files, 0.3))
        res = align([r["text"] for r in lines], texts)
        spans, bad = [], []
        for row, r in zip(lines, res):
            if r is None or r[2] < 0.5:
                bad.append(row["id"])
                spans.append(None)
            else:
                spans.append((segs[r[0]][0], segs[r[1] - 1][1]))
        if bad:
            sys.exit(f"NOT ALIGNED: {bad}. Re-record those lines with 2 s pauses; nothing was scored.")
    owner, cust = [], []
    for row, (s, e) in zip(lines, spans):
        clip = f"holdout2/clips/{row['id']}.ogg"
        cut(src, ROOT / "eval" / clip, s, e, total)
        common = {"clip": clip, "source": "real", "script_id": row["id"], "voice": "real", "style": "counter",
                  "noise": "none", "noisy": row["noisy"], "holdout": row["holdout"]}
        if row["set"] == "owner":
            owner.append({**common, "intent": row["intent"], "customer_id": row["customer_id"], "item": row["item"],
                          "amount_inr": row["amount_inr"]})
        else:
            cust.append({**common, "proposal_amount": row["proposal_amount"], "verdict": row["verdict"],
                         "heard_amount": row["heard_amount"], "replay_of": ""})
    for name, rows in (("owner_labels.csv", owner), ("customer_labels.csv", cust)):
        with (OUT / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    print(f"split by {how}: {len(owner)} owner + {len(cust)} customer clips")
    subprocess.run(["gcloud", "--configuration=bolkhata", "storage", "cp", "-r", str(OUT / "clips"),
                    "gs://bolkhata-demo-clips/eval/holdout2/", "--quiet"], check=False, shell=sys.platform == "win32")
    before = set((ROOT / "eval" / "results").glob("*_eval_holdout2_*.csv"))
    subprocess.run([sys.executable, str(ROOT / "scripts" / "eval.py"), "--set", "holdout2", "--max-usd", "0.2"], check=True)
    out = sorted(set((ROOT / "eval" / "results").glob("*_eval_holdout2_*.csv")) - before
                 - set((ROOT / "eval" / "results").glob("*_usage.csv")))[-1]
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    o = [r for r in rows if r["set"] == "owner"]
    c = [r for r in rows if r["set"] == "customer"]
    ok = sum(r["right"] == "True" for r in o)
    wrong = sum(r.get("wrong_commit") == "True" for r in c)
    yes = [r for r in c if r.get("should_commit") == "True"]
    rec = sum(r.get("outcome") == "committed" for r in yes)
    result = {"owner_right": ok, "owner_n": len(o), "wrong_commits": wrong, "verifier_yes": rec,
              "verifier_n": len(yes), "results_csv": str(out.relative_to(ROOT)).replace("\\", "/"), "split": how}
    RESULT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    readme = ROOT / "README.md"
    text = readme.read_text(encoding="utf-8").splitlines()
    row = (f"{MARK} (12 new lines, after fixes, honest) | **{ok}/{len(o)}** | **{wrong}** | "
           f"**{rec}/{len(yes)}** |")
    text = [row if ln.startswith(MARK) else ln for ln in text]
    readme.write_text("\n".join(text) + "\n", encoding="utf-8")
    subprocess.run(["py", "-3.12", str(ROOT / "docs" / "make_impact_card.py")], check=False)
    print(f"HOLDOUT 2: owner {ok}/{len(o)}, wrong commits {wrong}, verifier {rec}/{len(yes)}; README + impact card updated")


if __name__ == "__main__":
    main()

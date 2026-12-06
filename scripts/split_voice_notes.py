"""Split the 4 recorded voice notes into one clip per script line and write the real-set labels.

Input: eval/raw/voice_note_<n>.<any audio ext> (n = 1..4, the `voice_note` column of eval/script_lines.csv).
The lines in each note are read in script order with a pause (2 s is safest, at least 1 s) between lines.
ffmpeg silencedetect finds the pauses. The script searches a small grid of silence thresholds until the
number of speech segments equals the number of script lines for that note; if no setting matches, it
stops and prints the counts, so a wrong split is never labelled.

Output (audio is git-ignored and goes to the private bucket, never to the repo):
  eval/real/clips/<id>.ogg        16 kHz mono Opus, 0.15 s padding each side
  eval/real/owner_labels.csv      same columns as eval/synthetic/owner_labels.csv
  eval/real/customer_labels.csv   same columns as eval/synthetic/customer_labels.csv
  eval/real/split_report.csv      note, id, start_s, end_s, dur_s, threshold used

Usage:  uv run python scripts/split_voice_notes.py [--notes 1,2,3,4] [--dry-run]
"""
from __future__ import annotations

import argparse
import csv
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW, OUT = ROOT / "eval" / "raw", ROOT / "eval" / "real"
PAD = 0.15
GRID = [(db, d) for d in (1.5, 1.2, 1.0, 0.8, 0.6, 0.5) for db in (-35, -30, -40, -28, -45, -25)]   # longest pause first: pauses inside a line are shorter


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def speech_segments(path: Path, noise_db: int, min_sil: float, total: float) -> list[tuple[float, float]]:
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
                          f"silencedetect=noise={noise_db}dB:d={min_sil}", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", err)]
    sil = list(zip(starts, ends + [total] * (len(starts) - len(ends))))
    segs, t = [], 0.0
    for s, e in sil:
        if s - t > 0.25:                       # ignore clicks shorter than 0.25 s
            segs.append((max(0.0, t), s))
        t = e
    if total - t > 0.25:
        segs.append((t, total))
    return segs


def cut(src: Path, dst: Path, start: float, end: float, total: float, pad: float = PAD) -> None:
    s, e = max(0.0, start - pad), min(total, end + pad)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
                    "-i", str(src), "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "32k", str(dst)], check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes", default="1,2,3,4")
    ap.add_argument("--dry-run", action="store_true", help="find the split, cut nothing")
    a = ap.parse_args()
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found")
    lines = list(csv.DictReader((ROOT / "eval" / "script_lines.csv").open(encoding="utf-8")))
    (OUT / "clips").mkdir(parents=True, exist_ok=True)
    owner, cust, report, failed = [], [], [], []
    for n in a.notes.split(","):
        want = [r for r in lines if r["voice_note"] == n]
        src = next(iter(sorted(RAW.glob(f"voice_note_{n}.*"))), None)
        if not src:
            failed.append(f"note {n}: no file eval/raw/voice_note_{n}.*"); continue
        total = duration(src)
        hit = None
        for db, d in GRID:
            segs = speech_segments(src, db, d, total)
            if len(segs) == len(want):
                hit = (db, d, segs); break
        if not hit:
            counts = sorted({len(speech_segments(src, db, d, total)) for db, d in GRID})
            failed.append(f"note {n}: want {len(want)} lines, segment counts seen {counts}"); continue
        db, d, segs = hit
        print(f"note {n}: {len(want)} lines, threshold {db} dB / {d} s, {total:.1f} s audio")
        for row, (s, e) in zip(want, segs):
            report.append({"note": n, "id": row["id"], "start_s": f"{s:.2f}", "end_s": f"{e:.2f}",
                           "dur_s": f"{e - s:.2f}", "threshold": f"{db}dB/{d}s"})
            clip = f"real/clips/{row['id']}.ogg"
            if not a.dry_run:
                cut(src, ROOT / "eval" / clip, s, e, total)
            common = {"clip": clip, "source": "real", "script_id": row["id"], "noise": "tv" if row["noisy"] == "1" else "none",
                      "noisy": row["noisy"], "holdout": row["holdout"]}
            if row["set"] == "owner":
                owner.append({**common, "intent": row["intent"], "customer_id": row["customer_id"], "item": row["item"],
                              "amount_inr": row["amount_inr"], "voice": "real", "style": "counter"})
            else:
                cust.append({**common, "proposal_amount": row["proposal_amount"], "verdict": row["verdict"],
                             "heard_amount": row["heard_amount"], "voice": "real", "style": "counter"})
    for name, rows, cols in [
            ("owner_labels.csv", owner, "clip,intent,customer_id,item,amount_inr,source,script_id,voice,style,noise,noisy,holdout"),
            ("customer_labels.csv", cust, "clip,proposal_amount,verdict,heard_amount,source,script_id,voice,style,noise,noisy,holdout"),
            ("split_report.csv", report, "note,id,start_s,end_s,dur_s,threshold")]:
        with (OUT / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols.split(","))
            w.writeheader(); w.writerows(rows)
    short = [r for r in report if float(r["dur_s"]) < 0.8]
    print(f"owner clips {len(owner)}, customer clips {len(cust)}; segments under 0.8 s: {[r['id'] for r in short]}")
    if failed:
        print("NOT SPLIT:\n  " + "\n  ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()

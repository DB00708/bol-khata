"""Align voice-note audio to script lines by transcript, when pauses are too short for split_voice_notes.py.

1. Cut each note into small pieces at short pauses (ffmpeg silencedetect); pieces over 4 s are cut again
   with a finer setting. More pieces than lines is fine.
2. Transcribe every piece with gemini-3.8-flash (Latin letters, words as spoken).
3. Dynamic programming: each script line takes a run of consecutive pieces; a piece may be skipped
   (a cough, a restart). Score = text similarity of the run's transcript to the line's script text.
4. Lines whose best match is below --min-sim are NOT labelled; they are listed instead.

Output is the same as split_voice_notes.py (eval/real/clips, owner_labels.csv, customer_labels.csv)
plus eval/real/align_report.csv (id, start, end, similarity, transcript). Audio stays git-ignored.

Usage:  uv run python scripts/align_voice_notes.py --notes 1,2,4 [--min-sim 0.45] [--max-usd 1.0]
        uv run python scripts/align_voice_notes.py --manual eval/real/alignment.csv
          (--manual: cut and label from a reviewed alignment file: id,note,start_s,end_s,how; then re-transcribe
           every clip into eval/real/manual_check.csv. Replay lines (role "replay", text "(copy of Rxx)") are byte
           copies of the original clip.)
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import difflib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.split_voice_notes import OUT, RAW, cut, duration, speech_segments  # noqa: E402

MODEL = "gemini-3.8-flash"
PROMPT = ("Transcribe this short Hindi/Hinglish audio exactly as spoken, in Latin letters (Hinglish romanization). "
          "Write numbers as the spoken words, not digits. If there is no speech, answer exactly: (none)")
MAX_RUN = 8


def pieces(path: Path) -> list[tuple[float, float]]:
    total = duration(path)
    base = speech_segments(path, -30, 0.25, total)
    out: list[tuple[float, float]] = []
    for s, e in base:
        if e - s <= 4.0:
            out.append((s, e)); continue
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td) / "p.wav"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", f"{s:.3f}", "-to", f"{e:.3f}", "-i", str(path),
                            str(sub)], check=True)
            inner = speech_segments(sub, -24, 0.15, e - s)
        out.extend((s + a, s + b) for a, b in inner) if len(inner) > 1 else out.append((s, e))
    return out


def norm(t: str) -> list[str]:
    t = t.lower().replace("₹", " rupaye ")
    return re.findall(r"[a-z]+|\d+", t)


def sim(a: str, b: str) -> float:
    x, y = norm(a), norm(b)
    if not x or not y:
        return 0.0
    return difflib.SequenceMatcher(None, x, y).ratio()


def align(lines: list[str], texts: list[str]) -> list[tuple[int, int, float] | None]:
    """best[i][j]: best score placing the first i lines in the first j pieces. Skip a piece: -0.15."""
    n, m, NEG = len(lines), len(texts), -1e9
    best = [[NEG] * (m + 1) for _ in range(n + 1)]
    back: list[list[tuple | None]] = [[None] * (m + 1) for _ in range(n + 1)]
    best[0][0] = 0.0
    for j in range(1, m + 1):
        best[0][j], back[0][j] = best[0][j - 1] - 0.15, ("skip",)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if best[i][j - 1] - 0.15 > best[i][j]:
                best[i][j], back[i][j] = best[i][j - 1] - 0.15, ("skip",)
            for k in range(1, min(MAX_RUN, j) + 1):
                if best[i - 1][j - k] <= NEG / 2:
                    continue
                s = sim(" ".join(texts[j - k:j]), lines[i - 1])
                if best[i - 1][j - k] + s > best[i][j]:
                    best[i][j], back[i][j] = best[i - 1][j - k] + s, ("take", k, s)
    res: list = [None] * n
    i, j = n, m
    while i > 0 or j > 0:
        b = back[i][j]
        if b is None:
            break
        if b[0] == "skip":
            j -= 1
        else:
            res[i - 1] = (j - b[1], j, b[2]); i -= 1; j -= b[1]
    return res


async def transcribe_all(clips: list[Path], max_usd: float) -> list[str]:
    from google.genai import types
    from app.config import settings
    from app.llm.client import make_genai_client
    c = make_genai_client(settings.project, "global")
    sem = asyncio.Semaphore(8)
    spent = [0.0]

    async def one(p: Path) -> str:
        async with sem:
            if spent[0] > max_usd:
                return "(budget)"
            for attempt in range(3):
                try:
                    r = await c.aio.models.generate_content(model=MODEL, contents=[types.Content(role="user", parts=[
                        types.Part.from_bytes(data=p.read_bytes(), mime_type="audio/ogg"), types.Part(text=PROMPT)])],
                        config=types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="LOW"),
                                                           temperature=0))
                    u = r.usage_metadata
                    spent[0] += ((u.prompt_token_count or 0) * 1.0 + ((u.candidates_token_count or 0)
                                 + (u.thoughts_token_count or 0)) * 3.75) / 1e6   # audio-in price upper bound
                    return " ".join((r.text or "").split())
                except Exception as e:  # noqa: BLE001
                    if attempt == 2:
                        return f"(error {type(e).__name__})"
                    await asyncio.sleep(2 * (attempt + 1))
    out = await asyncio.gather(*(one(p) for p in clips))
    print(f"transcribed {len(clips)} pieces, about ${spent[0]:.3f}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes", default="1,2,4")
    ap.add_argument("--min-sim", type=float, default=0.45)
    ap.add_argument("--max-usd", type=float, default=1.0)
    ap.add_argument("--manual", default="")
    a = ap.parse_args()
    if a.manual:
        manual(Path(a.manual), a.max_usd)
        return
    lines = list(csv.DictReader((ROOT / "eval" / "script_lines.csv").open(encoding="utf-8")))
    (OUT / "clips").mkdir(parents=True, exist_ok=True)
    piece_dir = OUT / "pieces"
    piece_dir.mkdir(exist_ok=True)
    owner, cust, report, missing = [], [], [], []
    for n in a.notes.split(","):
        want = [r for r in lines if r["voice_note"] == n]
        src = next(iter(sorted(RAW.glob(f"voice_note_{n}.*"))))
        total = duration(src)
        segs = pieces(src)
        files = []
        for k, (s, e) in enumerate(segs):
            f = piece_dir / f"n{n}_{k:03d}.ogg"
            cut(src, f, s, e, total)
            files.append(f)
        texts = asyncio.run(transcribe_all(files, a.max_usd))
        with (OUT / f"pieces_note{n}.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh); w.writerow(["k", "start", "end", "text"])
            w.writerows([k, f"{s:.2f}", f"{e:.2f}", t] for k, ((s, e), t) in enumerate(zip(segs, texts)))
        res = align([r["text"] for r in want], texts)
        print(f"note {n}: {len(want)} lines, {len(segs)} pieces")
        for row, r in zip(want, res):
            if r is None or r[2] < a.min_sim:
                missing.append(f"{row['id']} (best sim {r[2]:.2f})" if r else row["id"])
                report.append({"id": row["id"], "start_s": "", "end_s": "", "sim": f"{r[2]:.2f}" if r else "",
                               "script": row["text"], "heard": " / ".join(texts[r[0]:r[1]]) if r else ""})
                continue
            j0, j1, s = r
            st, en = segs[j0][0], segs[j1 - 1][1]
            clip = f"real/clips/{row['id']}.ogg"
            cut(src, ROOT / "eval" / clip, st, en, total)
            report.append({"id": row["id"], "start_s": f"{st:.2f}", "end_s": f"{en:.2f}", "sim": f"{s:.2f}",
                           "script": row["text"], "heard": " / ".join(texts[j0:j1])})
            common = {"clip": clip, "source": "real", "script_id": row["id"],
                      "noise": "tv" if row["noisy"] == "1" else "none", "noisy": row["noisy"], "holdout": row["holdout"],
                      "voice": "real", "style": "counter"}
            if row["set"] == "owner":
                owner.append({**common, "intent": row["intent"], "customer_id": row["customer_id"], "item": row["item"],
                              "amount_inr": row["amount_inr"]})
            else:
                cust.append({**common, "proposal_amount": row["proposal_amount"], "verdict": row["verdict"],
                             "heard_amount": row["heard_amount"]})
    write = lambda name, rows, cols: _write(OUT / name, rows, cols)  # noqa: E731
    write("owner_labels.csv", owner, "clip,intent,customer_id,item,amount_inr,source,script_id,voice,style,noise,noisy,holdout")
    write("customer_labels.csv", cust, "clip,proposal_amount,verdict,heard_amount,source,script_id,voice,style,noise,noisy,holdout")
    write("align_report.csv", report, "id,start_s,end_s,sim,script,heard")
    print(f"labelled owner {len(owner)}, customer {len(cust)}; NOT aligned: {missing or 'none'}")


def manual(path: Path, max_usd: float) -> None:
    import shutil
    lines = {r["id"]: r for r in csv.DictReader((ROOT / "eval" / "script_lines.csv").open(encoding="utf-8"))}
    al = list(csv.DictReader(path.open(encoding="utf-8")))
    (OUT / "clips").mkdir(parents=True, exist_ok=True)
    totals: dict[str, float] = {}
    for r in al:
        src = next(iter(sorted(RAW.glob(f"voice_note_{r['note']}.*"))))
        totals.setdefault(r["note"], duration(src))
        pad = 0.03 if "split inside" in r["how"] else PAD_MANUAL      # a split point must not bleed into the neighbour
        cut(src, OUT / "clips" / f"{r['id']}.ogg", float(r["start_s"]), float(r["end_s"]), totals[r["note"]], pad)
    done = {r["id"] for r in al}
    for lid, row in lines.items():
        m = re.match(r"\(copy of (\w+)\)", row["text"])
        if row["role"] == "replay" and m and m.group(1) in done:
            shutil.copyfile(OUT / "clips" / f"{m.group(1)}.ogg", OUT / "clips" / f"{lid}.ogg")
            done.add(lid)
    owner, cust = [], []
    for lid, row in lines.items():
        if lid not in done:
            continue
        common = {"clip": f"real/clips/{lid}.ogg", "source": "real", "script_id": lid,
                  "noise": "tv" if row["noisy"] == "1" else "none", "noisy": row["noisy"], "holdout": row["holdout"],
                  "voice": "real", "style": "counter"}
        if row["set"] == "owner":
            owner.append({**common, "intent": row["intent"], "customer_id": row["customer_id"], "item": row["item"],
                          "amount_inr": row["amount_inr"]})
        else:
            m = re.match(r"\(copy of (\w+)\)", row["text"])
            cust.append({**common, "proposal_amount": row["proposal_amount"], "verdict": row["verdict"],
                         "heard_amount": row["heard_amount"], "replay_of": m.group(1) if row["role"] == "replay" and m else ""})
    _write(OUT / "owner_labels.csv", owner, "clip,intent,customer_id,item,amount_inr,source,script_id,voice,style,noise,noisy,holdout")
    _write(OUT / "customer_labels.csv", cust,
           "clip,proposal_amount,verdict,heard_amount,source,script_id,voice,style,noise,noisy,holdout,replay_of")
    ids = [lid for lid in lines if lid in done and lines[lid]["role"] != "replay"]
    texts = asyncio.run(transcribe_all([OUT / "clips" / f"{i}.ogg" for i in ids], max_usd))
    rows = [{"id": i, "script": lines[i]["text"], "heard": t, "sim": f"{sim(t, lines[i]['text']):.2f}"} for i, t in zip(ids, texts)]
    _write(OUT / "manual_check.csv", rows, "id,script,heard,sim")
    missing = [lid for lid in lines if lid not in done]
    print(f"labelled owner {len(owner)}, customer {len(cust)}; not recorded: {missing or 'none'}")


PAD_MANUAL = 0.15


def _write(path: Path, rows: list[dict], cols: str) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols.split(","))
        w.writeheader(); w.writerows(rows)


if __name__ == "__main__":
    main()

"""Synthetic eval slice (Decision Log D13).

Generates Recording Script lines (eval/script_lines.csv, synth=1) with Gemini 3.8 Flash-Lite
TTS prebuilt voices, mixes code-made shop/TV noise into about a third, converts to Ogg Opus
16 kHz mono, and writes label CSVs with source=synthetic. UNCLEAR / mumble / noise-only /
replay lines are never synthesized: they come only from real audio.

Docs checked 4 Dec 2026: 30 prebuilt voices, no gender listed; pace via speech_metadata.style
("speaking slowly" / "speaking rapidly"); accent can't be set through style; output WAV
16-bit 24 kHz mono; audio output measured at 25 tokens/s.

Usage:
  uv run python scripts/synth_eval.py probe-voices          # ~30 short clips, pitch per voice
  uv run python scripts/synth_eval.py generate --voices-per-line 10 --budget-inr 45
  uv run python scripts/synth_eval.py labels
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from google.genai import types  # noqa: E402

from app.config import settings  # noqa: E402
from app.llm.client import (GeminiClient, ListSink, LlmOk, LlmRequest, RateLimited, Unavailable,  # noqa: E402
                            genai_transport, make_genai_client)

OUT = ROOT / "eval" / "synthetic"
WAV = OUT / "wav"
CLIPS = OUT / "clips"
INR_PER_USD = 92.97          # Open Questions 16
ALL_VOICES = ["Achernar", "Achird", "Algenib", "Algieba", "Alnilam", "Aoede", "Autonoe", "Callirrhoe",
              "Charon", "Despina", "Enceladus", "Erinome", "Fenrir", "Gacrux", "Iapetus", "Kore",
              "Laomedeia", "Leda", "Orus", "Puck", "Pulcherrima", "Rasalgethi", "Sadachbia",
              "Sadaltager", "Schedar", "Sulafat", "Umbriel", "Vindemiatrix", "Zephyr", "Zubenelgenubi"]
STYLES = [None, "speaking slowly", "speaking rapidly"]
NOISES = ["babble", "shop", "tv"]


# ------------------------------------------------------------------ audio helpers
def wav_to_array(data: bytes) -> tuple[np.ndarray, int]:
    w = wave.open(io.BytesIO(data))
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return pcm, w.getframerate()


def median_f0(x: np.ndarray, sr: int) -> float:
    """Rough pitch: autocorrelation peak per 40 ms voiced frame, 70-400 Hz."""
    n = int(0.04 * sr)
    f0s = []
    for i in range(0, len(x) - n, n):
        f = x[i:i + n] - x[i:i + n].mean()
        if np.sqrt((f ** 2).mean()) < 0.02:
            continue
        ac = np.correlate(f, f, "full")[n - 1:]
        lo, hi = int(sr / 400), int(sr / 70)
        lag = lo + int(np.argmax(ac[lo:hi]))
        if ac[lag] > 0.3 * ac[0]:
            f0s.append(sr / lag)
    return float(np.median(f0s)) if f0s else 0.0


def rng_for(key: str) -> np.random.Generator:
    return np.random.default_rng(int(hashlib.sha256(key.encode()).hexdigest()[:8], 16))


def make_noise(kind: str, n: int, sr: int, rng: np.random.Generator, babble_src: list[np.ndarray]) -> np.ndarray:
    if kind == "babble" and babble_src:            # 2-3 other voices far away: "a second voice"
        out = np.zeros(n, np.float32)
        for _ in range(int(rng.integers(2, 4))):
            src = babble_src[int(rng.integers(len(babble_src)))]
            start = int(rng.integers(0, max(1, n // 3)))
            seg = np.resize(src, n - start)
            out[start:] += seg * rng.uniform(0.5, 1.0)
        return out
    white = rng.standard_normal(n).astype(np.float32)
    if kind == "shop":                              # brown rumble + coin/bag clicks
        brown = np.cumsum(white)
        brown = (brown - np.convolve(brown, np.ones(400) / 400, "same")) / 40
        clicks = np.zeros(n, np.float32)
        for _ in range(int(rng.integers(3, 8))):
            p = int(rng.integers(0, n - 800))
            clicks[p:p + 800] += rng.standard_normal(800).astype(np.float32) * np.exp(-np.arange(800) / 120) * 3
        return brown + clicks
    # "tv": band-limited noise with a slow amplitude wobble, like speech/music from a speaker
    k = np.ones(8) / 8
    tv = np.convolve(white, k, "same")
    wobble = 0.6 + 0.4 * np.sin(2 * np.pi * rng.uniform(1.5, 4.0) * np.arange(n) / sr)
    return tv * wobble


def mix_at_snr(speech: np.ndarray, noise: np.ndarray, snr_db: float) -> np.ndarray:
    ps = float((speech ** 2).mean()) + 1e-9
    pn = float((noise ** 2).mean()) + 1e-9
    out = speech + noise * np.sqrt(ps / (pn * 10 ** (snr_db / 10)))
    return out / max(1.0, float(np.abs(out).max()) / 0.95)


def to_opus(x: np.ndarray, sr: int, dest: Path) -> None:
    """Ogg Opus, 16 kHz mono, phone-mic band (100 Hz - 7 kHz), as the PWA records."""
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
                    "-af", "highpass=f=100,lowpass=f=7000", "-ar", "16000", "-ac", "1",
                    "-c:a", "libopus", "-b:a", "24k", str(dest)], input=pcm, check=True)


# ------------------------------------------------------------------ TTS
def tts_request(text: str, voice: str, style: str | None) -> LlmRequest:
    part = types.Part(text=text, speech_metadata=types.SpeechMetadata(style=style) if style else None)
    cfg = types.GenerateContentConfig(response_modalities=["AUDIO"],
                                      speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(voice=voice)))
    return LlmRequest(op="tts_synth_eval", model=settings.model_tts, prompt_version="synth-v1",
                      contents=[types.Content(role="user", parts=[part])], config=cfg)


async def synth(client: GeminiClient, text: str, voice: str, style: str | None) -> bytes | None:
    for attempt in range(4):                       # outer backoff for 429 / 5xx (offline job, not the hot path)
        r = await client.call(tts_request(text, voice, style), time.monotonic() + 30)
        if isinstance(r, LlmOk):
            return r.response.candidates[0].content.parts[0].inline_data.data
        if isinstance(r, (RateLimited, Unavailable)):
            await asyncio.sleep(2 ** attempt + 1)
            continue
        print(f"  ! {voice} {style}: {type(r).__name__} {r}")
        return None
    return None


def spent_inr(sink: ListSink) -> float:
    return sum(r["cost_usd"] for r in sink.rows) * INR_PER_USD


def write_usage(sink: ListSink, name: str) -> None:
    path = OUT / name
    keys = ["call_id", "op", "model", "attempt", "input_tokens", "output_tokens", "cost_usd", "latency_ms", "outcome", "result"]
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, keys, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(sink.rows)


async def probe_voices() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    sink = ListSink()
    client = GeminiClient(genai_transport(make_genai_client(settings.project, "global")), sink)
    sem = asyncio.Semaphore(6)
    results = {}

    async def one(v):
        async with sem:
            data = await synth(client, "Haan ji, do sau rupaye theek hai.", v, None)
            if data:
                x, sr = wav_to_array(data)
                results[v] = median_f0(x, sr)

    await asyncio.gather(*(one(v) for v in ALL_VOICES))
    with (OUT / "voices.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["voice", "median_f0_hz", "pitch_class"])
        for v, f0 in sorted(results.items(), key=lambda kv: kv[1]):
            w.writerow([v, round(f0, 1), "low" if f0 < 165 else "high"])
    write_usage(sink, "usage.csv")
    print(f"probed {len(results)}/30 voices, spent ₹{spent_inr(sink):.2f}")
    for v, f0 in sorted(results.items(), key=lambda kv: kv[1]):
        print(f"  {v:14s} {f0:6.1f} Hz")


def pick_voices(n: int = 20) -> list[str]:
    """The n/2 lowest and n/2 highest median-pitch voices: a spread of deep and high voices
    (the docs list no gender, so pitch is the proxy)."""
    rows = sorted(csv.DictReader((OUT / "voices.csv").open(encoding="utf-8")), key=lambda r: float(r["median_f0_hz"]))
    names = [r["voice"] for r in rows]
    return names[: n // 2] + names[-(n // 2):]


def plan(voices_per_line: int) -> list[dict]:
    lines = [r for r in csv.DictReader((ROOT / "eval" / "script_lines.csv").open(encoding="utf-8")) if r["synth"] == "1"]
    voices = pick_voices(20)
    jobs = []
    for i, line in enumerate(lines):
        for j in range(voices_per_line):
            v = voices[(i + 2 * j) % len(voices)]
            style = STYLES[(i + j) % 3]
            key = f"{line['id']}|{v}|{style}"
            noise = NOISES[(i + j) % 3] if int(hashlib.sha256(key.encode()).hexdigest(), 16) % 3 == 0 else ""
            name = f"{line['id']}__{v}__{(style or 'normal').replace('speaking ', '')}{'__' + noise if noise else ''}"
            jobs.append({"line": line, "voice": v, "style": style, "noise": noise, "name": name})
    return jobs


async def generate(voices_per_line: int, budget_inr: float, concurrency: int) -> None:
    WAV.mkdir(parents=True, exist_ok=True)
    jobs = plan(voices_per_line)
    todo = [j for j in jobs if not (WAV / f"{j['line']['id']}__{j['voice']}__{(j['style'] or 'normal').replace('speaking ', '')}.wav").exists()]
    est = len(todo) * 0.0005 * INR_PER_USD
    print(f"{len(jobs)} clips planned, {len(todo)} to synthesize, estimate ₹{est:.0f}, hard stop ₹{budget_inr:.0f}")
    sink = ListSink()
    client = GeminiClient(genai_transport(make_genai_client(settings.project, "global")), sink)
    sem = asyncio.Semaphore(concurrency)
    stop = asyncio.Event()
    done = 0

    async def one(j):
        nonlocal done
        async with sem:
            if stop.is_set():
                return
            if spent_inr(sink) >= budget_inr:
                stop.set()
                print(f"BUDGET STOP at ₹{spent_inr(sink):.2f}")
                return
            data = await synth(client, j["line"]["text"], j["voice"], j["style"])
            if data:
                (WAV / f"{j['line']['id']}__{j['voice']}__{(j['style'] or 'normal').replace('speaking ', '')}.wav").write_bytes(data)
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{len(todo)}  spent ₹{spent_inr(sink):.2f}")

    t0 = time.time()
    await asyncio.gather(*(one(j) for j in todo))
    write_usage(sink, "usage.csv")
    print(f"synthesized {done} clips in {time.time() - t0:.0f} s, spent ₹{spent_inr(sink):.2f} this run")
    postprocess(jobs)


def postprocess(jobs: list[dict]) -> None:
    CLIPS.mkdir(parents=True, exist_ok=True)
    cache: dict[str, tuple[np.ndarray, int]] = {}
    for p in WAV.glob("*.wav"):
        cache[p.stem] = wav_to_array(p.read_bytes())
    babble = [x for x, _ in list(cache.values())[:40]]
    made = 0
    for j in jobs:
        stem = f"{j['line']['id']}__{j['voice']}__{(j['style'] or 'normal').replace('speaking ', '')}"
        if stem not in cache:
            continue
        dest = CLIPS / f"{j['name']}.ogg"
        if dest.exists():
            continue
        x, sr = cache[stem]
        if j["noise"]:
            rng = rng_for(j["name"])
            pad = np.zeros(int(sr * rng.uniform(0.3, 0.8)), np.float32)
            x = np.concatenate([pad, x, pad])
            others = [b for b in babble if b is not cache[stem][0]]
            x = mix_at_snr(x, make_noise(j["noise"], len(x), sr, rng, others), float(rng.uniform(5, 15)))
        to_opus(x, sr, dest)
        made += 1
    print(f"wrote {made} new ogg clips to {CLIPS.relative_to(ROOT)}")
    write_labels(jobs)


def write_labels(jobs: list[dict]) -> None:
    present = {p.stem for p in CLIPS.glob("*.ogg")}
    own = OUT / "owner_labels.csv"
    cus = OUT / "customer_labels.csv"
    extra = ["source", "script_id", "voice", "style", "noise", "noisy", "holdout"]
    with own.open("w", newline="", encoding="utf-8") as fo, cus.open("w", newline="", encoding="utf-8") as fc:
        wo = csv.writer(fo)
        wc = csv.writer(fc)
        wo.writerow(["clip", "intent", "customer_id", "item", "amount_inr"] + extra)
        wc.writerow(["clip", "proposal_amount", "verdict", "heard_amount"] + extra)
        n_o = n_c = 0
        for j in jobs:
            if j["name"] not in present:
                continue
            L = j["line"]
            tail = ["synthetic", L["id"], j["voice"], j["style"] or "normal", j["noise"] or "none",
                    "1" if j["noise"] else "0", L["holdout"]]
            clip = f"synthetic/clips/{j['name']}.ogg"
            if L["set"] == "owner":
                wo.writerow([clip, L["intent"], L["customer_id"], L["item"], L["amount_inr"]] + tail)
                n_o += 1
            else:
                wc.writerow([clip, L["proposal_amount"], L["verdict"], L["heard_amount"]] + tail)
                n_c += 1
    print(f"labels: {n_o} owner rows, {n_c} customer rows")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe-voices")
    g = sub.add_parser("generate")
    g.add_argument("--voices-per-line", type=int, default=10)
    g.add_argument("--budget-inr", type=float, default=45.0)
    g.add_argument("--concurrency", type=int, default=6)
    sub.add_parser("labels")
    a = ap.parse_args()
    if a.cmd == "probe-voices":
        asyncio.run(probe_voices())
    elif a.cmd == "generate":
        asyncio.run(generate(a.voices_per_line, a.budget_inr, a.concurrency))
    else:
        write_labels(plan(10))


if __name__ == "__main__":
    main()

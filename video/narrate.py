"""Narration for the part after the hook (Gemini TTS on Vertex AI, ADC). Writes one WAV per line to
video/raw/vo/, lays them on one track (raw/vo_rest.wav, video timeline) and appends captions to subs.srt.
Usage: uv run python video/narrate.py            (re-uses lines already rendered)"""
import io, re, subprocess, sys, wave
from pathlib import Path
from google import genai
from google.genai import types

V = Path(__file__).resolve().parent
OUT = V / "raw" / "vo"
OUT.mkdir(parents=True, exist_ok=True)
VOICE, MODEL, TOTAL, GAP = "Sadaltager", "gemini-3.8-flash-lite-tts", 114.9, 0.3
# (earliest start on the video timeline in seconds, text)
LINES = [
    (28.3, "On the shopkeeper's dashboard, two entries just came in by voice."),
    (33.4, "Ramesh gets each receipt on WhatsApp. He taps Sahi hai on one, and Galat hai on the other."),
    (48.7, "That is the proof: the shopkeeper's words, and Ramesh's own haan."),
    (53.4, "He agrees. The Pay button now asks for the full amount, and opens his UPI app."),
    (62.2, "He sends the payment screenshot. Gemini reads it, and code checks it against the bill."),
    (68.0, "Nothing is recorded yet. The shopkeeper verifies every payment, then taps Accept."),
    (75.2, "Ramesh hears back by name: Gupta ji confirmed the payment."),
    (79.6, "And the ledger keeps the proof for every entry."),
    (85.2, "A Gemini agent proposes each entry. A second Gemini call checks the customer's reply. Only then does code write it."),
    (93.4, "The same ledger runs as an agent, registered in Gemini Enterprise."),
    (100.2, "Measured on eighty-two real voice clips: zero wrong entries saved, eighty-six percent accuracy, and about eight paise per entry."),
    (109.0, "Bol Khata. Every entry has both voices as proof."),
]
NO_VOICE = (41.0, 48.5)          # the dispute voice note plays here


def tts(client, text: str) -> bytes:
    r = client.models.generate_content(model=MODEL, contents=text, config=types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)))))
    p = r.candidates[0].content.parts[0].inline_data
    if "wav" in (p.mime_type or ""):
        return p.data
    rate = int((re.search(r"rate=(\d+)", p.mime_type or "") or [0, 24000])[1])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(p.data)
    return buf.getvalue()


def dur(p: Path) -> float:
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)]))


def ts(x: float) -> str:
    h, m, s = int(x // 3600), int(x % 3600 // 60), x % 60
    return f"{h:02d}:{m:02d}:{int(s):02d},{int(round((s - int(s)) * 1000)):03d}"


client = None
t, plan = 0.0, []
for i, (start, text) in enumerate(LINES):
    f = OUT / f"l{i:02d}.wav"
    if not f.exists():
        client = client or genai.Client(vertexai=True, project="bolkhata-demo", location="global")
        f.write_bytes(tts(client, text))
    d = dur(f)
    at = max(start, t + GAP)
    if at < NO_VOICE[1] and at + d > NO_VOICE[0]:
        print(f"WARN line {i} overlaps the voice note: {at:.1f}-{at + d:.1f}")
    plan.append((at, d, text, f))
    t = at + d
    print(f"{i:2d} start {at:6.2f} (wanted {start:6.2f}) dur {d:5.2f} end {t:6.2f}  {text[:50]}")
if t > TOTAL:
    sys.exit(f"narration ends at {t:.1f}, after the video ({TOTAL})")

args, filt = [], []
for i, (at, d, _, f) in enumerate(plan):
    args += ["-i", str(f)]
    filt.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={int(at * 1000)}|{int(at * 1000)}[a{i}]")
filt.append("".join(f"[a{i}]" for i in range(len(plan))) + f"amix=inputs={len(plan)}:normalize=0,apad=whole_dur={TOTAL},atrim=duration={TOTAL}[o]")
subprocess.check_call(["ffmpeg", "-y", "-v", "error", *args, "-filter_complex", ";".join(filt), "-map", "[o]", str(V / "raw" / "vo_rest.wav")])

srt = (V / "subs.srt").read_text(encoding="utf-8")
head = re.split(r"\n(?=8\n)", srt.strip() + "\n")[0].strip()        # keep cues 1-7 (the hook)
cues = [f"{8 + i}\n{ts(at)} --> {ts(at + d + 0.15)}\n{text}" for i, (at, d, text, _) in enumerate(plan)]
(V / "subs.srt").write_text(head + "\n\n" + "\n\n".join(cues) + "\n", encoding="utf-8")
print("wrote raw/vo_rest.wav and", len(cues), "captions")

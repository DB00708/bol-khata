# Bol Khata: 2-minute demo video script (final)

Length: **1:59.5** (limit 2:00). Speech on camera is Hinglish. English subtitles are burned in (`subs.srt`).
No synthetic narration. The phone's own read-back voice is the app's voice.

Cast: **Cutie** (owner, holds the demo phone with the PWA) and **Cutu** (customer "Ramesh Sharma ji",
holds the phone with your allowlisted WhatsApp number).

| Time | Part | Source | Built by |
| --- | --- | --- | --- |
| 0:00–0:15 | Hook: "Maine nahi liya" | `ai/a_hook.mp4` | done |
| 0:15–1:08 | Take 1: credit by voice, receipt, proof | `raw/take1.*` (53 s used) | **you record** |
| 1:08–1:29.5 | Take 2: NAHI, disputed | `raw/take2.*` (21.5 s used) | **you record** |
| 1:29.5–1:44.5 | Architecture + Gemini Enterprise card | `ai/b_arch_ge.mp4` | done |
| 1:44.5–1:59.5 | Measured numbers + end card | `ai/c_impact_end.mp4` | done |

## AI parts (already rendered, 1920x1080, 30 fps, silent)

**0:00–0:15 Hook** (`clips_a/index.html`)
- 0.0 s: a paper udhaar khata page; 4 rows appear (Verma ji ₹55, Pinky didi ₹120, Ramesh Sharma atta ₹200, Raju ₹15).
- 0.6 s: caption "Every kirana runs on udhaar. Every month, someone says 'I never took that.'"
- 3.2 s: red box on "12 Nov · Ramesh Sharma · atta ₹200".
- 3.6 s: customer bubble "Maine nahi liya."
- 5.8 s: owner bubble "Copy mein likha hai!" / "…in the owner's own handwriting."
- 10.2 s: cut to brand green. 11.1 s "Bol Khata". 11.7 s "Speak the entry. The customer confirms in their own voice." 12.3 s "That recording is the proof."

**1:29.5–1:44.5 How it works** (`clips_b/index.html`)
- 0–8 s: `docs/architecture.png` with a slow push-in and 3 numbered captions:
  1. "The owner speaks. A Gemini agent on Cloud Run reads it back."
  2. "The customer says haan. A second Gemini call checks their voice note."
  3. "Only then does code write the entry, hash-chained in Firestore."
- 8–15 s: `evidence/ge_card.png` (Gemini Enterprise registration, state ENABLED, and two live Agent Runtime answers).

**1:44.5–1:59.5 Numbers and end card** (`clips_c/index.html`)
- 0–8.4 s: "Measured, not promised": 0 wrong commits · 1.27 s server time per turn · ₹0.08 per entry · 86% entry accuracy (the official before-fix real-set numbers).
- 8.4–15 s: "Bol Khata", live URL, repo URL, #BuildwithGemini.

## Real part: shot list (you film this)

Do this once, 10 minutes before filming, **after** `demo_reset`:
> **Send any WhatsApp message (for example "Hi") from Cutu's phone to the business number.**
> The proof voice note only goes out inside WhatsApp's 24-hour window, and `demo_reset` clears the window.

### Take 1 (target 53 s, film about 60 s)

| Take time | Video time | Who says or does what (exact line) | What must be on screen |
| --- | --- | --- | --- |
| 0–15 s | 0:15–0:30 | Cutie holds the button: **"Ramesh Sharma ji, do sau ka atta udhaar."** | PWA card: Ramesh Sharma, ₹200, atta; read-back text; the phone speaks it |
| 15–27 s | 0:30–0:42 | Cutu holds the button: **"Haan, do sau sahi hai."** | Card turns green "Ho gaya"; overlay with latency and ₹ cost |
| 27–37 s | 0:42–0:52 | Cutu shows the WhatsApp chat | Receipt arrives: ₹200 atta, kul baaki ₹1,450, hash |
| 37–53 s | 0:52–1:08 | Cutie holds the button: **"Ramesh Sharma ji ka proof bhejo."** | WhatsApp: a voice note arrives; play 2 s of it (Cutu's own "Haan, do sau sahi hai") |

### Take 2 (target 21.5 s, film about 30 s). Film right after take 1. No reset in between.

| Take time | Video time | Who says or does what | What must be on screen |
| --- | --- | --- | --- |
| 0–7 s | 1:08–1:15 | Cutu replies **NAHI** to the receipt in WhatsApp | The reply "NAHI" sent under the receipt |
| 7–21.5 s | 1:15–1:29.5 | Cutie opens the **Khata** tab, taps Ramesh Sharma | The ₹200 atta entry shows "Aapatti (disputed)" with a red border |

If a take runs long, trim the start with `-Take1Start` / `-Take2Start` (see `RECORDING.md`). If you change a take's
length, move its cues in `subs.srt` by the same amount.

## Captions (burned in from `subs.srt`)

| Time | Text |
| --- | --- |
| 0:05.8–0:10.1 (top) | Owner: "It's written in my copy!" |
| 0:15.5–0:21 | Owner: "Ramesh Sharma ji, 200 rupees of atta on credit." |
| 0:21–0:30 | Gemini reads the entry back. The model only proposes; nothing is written yet. |
| 0:30–0:35 | Customer: "Yes, 200 is right." |
| 0:35–0:42 | Code writes the entry only after the customer's own voice confirms the amount. |
| 0:42–0:52 | The customer gets a WhatsApp receipt: Rs 200 atta, balance Rs 1,450, entry hash. |
| 0:52–0:57 | Owner: "Send Ramesh Sharma ji's proof." |
| 0:57–1:08 | The customer's own confirmation arrives as a WhatsApp voice note. |
| 1:08–1:15 | If the customer disagrees, they reply NAHI to the receipt. |
| 1:15–1:29.4 | The entry is marked disputed on the owner's khata. Nothing is deleted: the voice note settles it. |

The AI parts at 1:29.5 and 1:44.5 carry their own English text, so they have no subtitle cues.

## Claims check (every claim is shown or measured)

- "Model proposes, code commits": shown by the read-back, then commit only after "haan".
- Receipt with hash, proof voice note, NAHI → disputed: shown live in the takes.
- Gemini Enterprise: the card is built from real API reads (`evidence/ge_registration.txt`, `evidence/agent_runtime_queries.txt`).
- 0 / 1.27 s / ₹0.08 / 86%: real-set eval of 6 Dec 2026 before fixes (`README.md`, eval table).

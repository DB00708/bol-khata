# Bol Khata: 2-minute demo video script (final)

Length: **1:59.5** (limit 2:00). Speech on camera is Hinglish. English subtitles are burned in (`subs.srt`).
No synthetic narration. The phone's own read-back voice is the app's voice.

Cast: **Cutie** (owner, holds the demo phone with the PWA) and **Cutu** (customer "Ramesh Sharma ji",
holds the phone with your allowlisted WhatsApp number).

| Time | Part | Source | Built by |
| --- | --- | --- | --- |
| 0:00–0:15 | Hook: "Maine nahi liya" | `ai/a_hook.mp4` | done |
| 0:15–0:52 | Take 1: credit by voice, read-back, "haan", receipt with buttons | `raw/take1.*` (37 s used) | **you record** |
| 0:52–1:29.5 | Take 2: "Galat hai", own voice note back, "Aapatti" | `raw/take2.*` (37.5 s used) | **you record** |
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

The real part is 74.5 s (limit 75 s). The "Pay karein → Maine pay kar diya → owner confirms → ₹0" beat
does not fit inside 2:00, so it is not filmed (it is live and tested; see `RECORDING.md`, optional extra).

Do this once, 10 minutes before filming, **after** `demo_reset`:
> **Send any WhatsApp message (for example "Hi") from Cutu's phone to the business number.**
> The buttons and the voice note only go out inside WhatsApp's 24-hour window. Outside it the receipt
> arrives as the approved template without buttons (fallback: Cutu types **NAHI**, same result).

### Take 1 (target 37 s, film about 45 s)

| Take time | Video time | Who says or does what (exact line) | What must be on screen |
| --- | --- | --- | --- |
| 0–13 s | 0:15–0:28 | Cutie holds the button: **"Ramesh Sharma ji, do sau ka atta udhaar."** | PWA card: Ramesh Sharma, ₹200, atta; read-back text; the phone speaks it |
| 13–25 s | 0:28–0:40 | Cutu holds the button: **"Haan, do sau sahi hai."** | Card turns green "Ho gaya"; overlay with latency and ₹ cost |
| 25–37 s | 0:40–0:52 | Cutu shows the WhatsApp chat | Receipt arrives: ₹200 atta udhaar, kul baaki ₹1,450, hash, buttons **Sahi hai** / **Galat hai** |

### Take 2 (target 37.5 s, film about 45 s). Film right after take 1. No reset in between.

| Take time | Video time | Who says or does what | What must be on screen |
| --- | --- | --- | --- |
| 0–6 s | 0:52–0:58 | Cutu taps **Galat hai** under the receipt | The tap; "Galat hai" appears as Cutu's reply |
| 6–18 s | 0:58–1:10 | Cutu plays 2 s of the voice note that arrives | A voice note (Cutu's own "Haan, do sau sahi hai") and the text "Ye aapki 6 Dec ki awaaz hai jisme aapne ₹200 atta confirm kiya tha. Hash …" |
| 18–37.5 s | 1:10–1:29.5 | Cutie opens the **Khata** tab, taps Ramesh Sharma, taps **▶ Customer ki awaaz** | The ₹200 atta entry: "Aapatti (disputed)" with a red border; balance still ₹1,450 |

If a take runs long, trim the start with `-Take1Start` / `-Take2Start` (see `RECORDING.md`). If you change a take's
length, move its cues in `subs.srt` by the same amount.

## Captions (burned in from `subs.srt`)

| Time | Text |
| --- | --- |
| 0:05.8–0:10.1 (top) | Owner: "It's written in my copy!" |
| 0:15.5–0:21 | Owner: "Ramesh Sharma ji, 200 rupees of atta on credit." |
| 0:21–0:28 | Gemini reads the entry back. The model only proposes; nothing is written yet. |
| 0:28–0:33 | Customer: "Yes, 200 is right." |
| 0:33–0:40 | Code writes the entry only after the customer's own voice confirms the amount. |
| 0:40–0:51.8 | The customer gets a WhatsApp receipt with the entry hash and two buttons: "Sahi hai" (right) or "Galat hai" (wrong). |
| 0:52–0:58 | If the customer taps "Galat hai"... |
| 0:58–1:10 | ...Bol Khata sends back their own confirmation as a voice note, with the date and the entry hash. |
| 1:10–1:29.4 | The owner's khata marks the entry disputed. The balance is unchanged: the voice note settles it. |

The AI parts at 1:29.5 and 1:44.5 carry their own English text, so they have no subtitle cues.

## Claims check (every claim is shown or measured)

- "Model proposes, code commits": shown by the read-back, then commit only after "haan".
- Receipt with hash and buttons, "Galat hai" → own voice note back → disputed, balance unchanged: shown live in the takes.
- Gemini Enterprise: the card is built from real API reads (`evidence/ge_registration.txt`, `evidence/agent_runtime_queries.txt`).
- 0 / 1.27 s / ₹0.08 / 86%: real-set eval of 6 Dec 2026 before fixes (`README.md`, eval table).

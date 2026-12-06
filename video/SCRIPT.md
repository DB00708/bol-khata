# Bol Khata: 2-minute demo video script (final, flow.md)

Length: **1:59.5** (limit 2:00). Speech on camera is Hinglish. English subtitles are burned in (`subs.srt`).
No synthetic narration. The phone's own read-back voice is the app's voice.

Cast: **Cutie** (owner, holds the demo phone with the PWA) and **Cutu** (customer "Ramesh Sharma ji",
holds the phone with the allowlisted WhatsApp number).

| Time | Part | Source | Built by |
| --- | --- | --- | --- |
| 0:00–0:15 | Hook: "Maine nahi liya" | `ai/a_hook.mp4` | done |
| 0:15–0:43 | Take 1: credit by voice → read-back → "haan" → receipt with buttons | `raw/take1.*` (28 s) | **you record** |
| 0:43–1:08 | Take 2: Galat hai → proof exchange voice note → "Haan, sahi hai" → Pay button | `raw/take2.*` (25 s) | **you record** |
| 1:08–1:16 | Take 3: tap Pay → UPI app opens with ₹1 → pay | `raw/take3.*` (8 s) | **you record** |
| 1:16–1:29.5 | Take 4: screenshot request → send screenshot → "Payment mil gaya" + owner card | `raw/take4.*` (13.5 s) | **you record** |
| 1:29.5–1:44.5 | Architecture + Gemini Enterprise card | `ai/b_arch_ge.mp4` | done |
| 1:44.5–1:59.5 | Measured numbers + end card | `ai/c_impact_end.mp4` | done |

Takes 3 and 4 are one continuous action. Stop recording after the UPI payment and start again just before the
screenshot request arrives (it comes 90 s after the Pay tap); the wait is not in the video.

## Real part: shot list (74.5 s)

### Take 1: credit by voice (28 s used, film about 35 s)

| Take time | Video time | Who says or does what (exact line) | What must be on screen |
| --- | --- | --- | --- |
| 0–5 s | 0:15–0:20 | Cutie holds the button: **"Ramesh Sharma ji, do sau ka atta udhaar."** | PWA Counter tab, recording |
| 5–10.5 s | 0:20–0:25.5 | (the phone speaks the read-back) | Card: Ramesh Sharma, ₹200, atta; read-back text |
| 10.5–14.5 s | 0:25.5–0:29.5 | Cutu holds the button: **"Haan, do sau sahi hai."** | Card listening |
| 14.5–19.5 s | 0:29.5–0:34.5 | | Card turns green "Ho gaya" |
| 19.5–28 s | 0:34.5–0:43 | Cutu shows WhatsApp | Receipt: "Namaste Ramesh Sharma ji, aaj HH:MM baje Gupta Kirana mein ₹200 atta udhaar likha gaya. Kul baaki ₹1,450." Buttons **Sahi hai** / **Galat hai** |

### Take 2: dispute resolved (25 s used, film about 35 s). Right after take 1.

| Take time | Video time | Who does what | What must be on screen |
| --- | --- | --- | --- |
| 0–4 s | 0:43–0:47 | Cutu taps **Galat hai** | The tap |
| 4–14 s | 0:47–0:57 | Cutu plays the voice note (about 6 s: owner's words, tone, own "haan") | Voice note, then the question: "…dukaandaar ne kaha "…", aur aapne confirm kiya tha. Abhi ₹1,250 baaki hai (₹200 vivaad mein)." Buttons **Haan, sahi hai** / **Dukaan se baat karni** |
| 14–18.5 s | 0:57–1:01.5 | Cutu taps **Haan, sahi hai** | The tap |
| 18.5–25 s | 1:01.5–1:08 | | "Shukriya Ramesh Sharma ji, aaj HH:MM wali ₹200 atta entry aapne sahi maani. Abhi ₹1,450 baaki hai." Button **₹1 Pay karein** |

### Take 3: Pay (8 s used, film about 15 s)

| Take time | Video time | Who does what | What must be on screen |
| --- | --- | --- | --- |
| 0–8 s | 1:08–1:16 | Cutu taps **₹1 Pay karein**, the UPI app opens, Cutu pays | UPI app: payee = the shop's UPI id, ₹1. Hide the UPI PIN screen (stop or cover before the PIN). |

### Take 4: screenshot check (13.5 s used, film about 20 s)

| Take time | Video time | Who does what | What must be on screen |
| --- | --- | --- | --- |
| 0–5 s | 1:16–1:21 | (the request arrives) | "Payment ho gaya ho to UPI app ka screenshot yahan bhejein." with **Maine pay kar diya** |
| 5–9 s | 1:21–1:25 | Cutu sends the UPI success screenshot | The image in the chat |
| 9–13.5 s | 1:25–1:29.5 | | "Payment mil gaya, dhanyavaad Ramesh Sharma ji! Aapka khata ab ₹1,449 hai." Cut to Cutie's PWA: **Payment verified** card with **Undo** |

## Claims check (every claim is shown or measured)

- "Model proposes, code commits": shown by the read-back, then the commit only after "haan".
- Receipt in plain words (time, item, amount; no hash or entry number), Galat hai → joined exchange → Haan, sahi hai → Pay: shown live.
- Pay asks for confirmed entries only: shown (₹200 held aside during the dispute, back after "Haan").
- Screenshot: "code checks payee, amount, time and a fresh UTR" is what `app/notifier/payproof.py` does. The video never says "bank-verified"; README says these are consistency checks.
- ₹1 is a demo override on the allowlisted phone (`DEMO_PAY_AMOUNT_INR=1`); the subtitle says so.
- Gemini Enterprise: the card is built from real API reads (`evidence/`). Hack2skill support confirmed the setup meets the requirement.
- 0 / 1.27 s / ₹0.08 / 86%: real-set eval of 6 Dec 2026 before fixes (`README.md`).

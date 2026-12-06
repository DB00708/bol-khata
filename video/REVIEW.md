# Video review log (final cut, 6 Dec 2026)

File: `video/out/BolKhata_demo_final.mp4` (local, gitignored). 1:54.9, 1920x1080, H.264 + AAC.

| Round | Reviewer | Result | Changes made |
| --- | --- | --- | --- |
| 1 | Gemini (`gemini-3.8-flash`, full MP4 with sound) | reviewer 6.8, judge 6.5, presentation 7.0. No personal data seen. GE card 6 s (1:33 to 1:39). Demo starts 0:28. | Black phone frame at ~1:01 replaced by a labelled "UPI app, payment screens hidden" card. |
| 1 | Privacy, frame check | Name, UTR, CRED screens blurred. Found: the Android "Open with" chooser showed installed bank apps. | Chooser covered by the same card. |
| 2 | Gemini, same prompt | reviewer 7, judge 7, presentation 7. No personal data. GE card 6 s. Demo starts 0:27. | None (remaining points are open items below). |
| 2 | Claims check against the deck | Nani story numbers, "shopkeeper verifies every payment", 0 / 86% / ₹0.08 / 1.27 s all match. Never says "bank-verified" or "auto-accepted". | None. |

Open items (not fixed, by decision or for lack of footage):
- No live shot of the spoken entry and the customer's "haan" at the counter. The two filmed entries were made through the real API with demo voice clips; the dashboard caption says so. The architecture card explains the two-voice step.
- Narration is Gemini TTS; "nani" and "khata" sound non-native.
- Small text on the dashboard and the architecture diagram is hard to read at phone size.
- Integrated loudness is -17.3 LUFS (target was -14).

## Round 3: narration from start to end, no music (6 Dec 2026)

Owner feedback on round 2: remove the music, and explain every scene by voice.

- `narrate.py` adds 12 Gemini TTS lines after the hook (28.3 s to 113.8 s). It leaves 41.0 to 48.5 s free for the customer's voice note.
- `assemble.ps1 -NoMusic` mixes the narration and drops the music bed.
- Burned captions: hook only. Later scenes have their own on-screen labels. The full `subs.srt` is the YouTube caption file.
- Checks: 1:54.9, 1080p, H.264 + AAC, -13.5 LUFS. Longest silent gap 2.6 s (cut to the architecture card).
- Gemini 3.8 Flash review: 6.8 / 6.5 / 7.2. Narration clear throughout. No personal data seen.
- Still open: no live shot of the spoken entry at the counter; small text on the dashboard and architecture card.

# Bol Khata: demo video script (final cut)

Length: **1:54.9** (limit 2:00). Build: `powershell -ExecutionPolicy Bypass -File video/assemble.ps1 -Out out/BolKhata_demo_final.mp4`.
Narration (start to end): Gemini TTS, voice Sadaltager. Hook lines: `clips_hook/hook.txt`. Lines after the hook: `narrate.py`. No music in the final cut (see `MUSIC.md`). Reviews: see `REVIEW.md`.

| Time | Part | Source |
| --- | --- | --- |
| 0:00–0:28 | Hook: the nani story (₹12,000 asked, 90 minutes, ₹9,500 agreed) | `ai/a_hook_nani.mp4` (HyperFrames project `clips_hook`) |
| 0:28–0:34 | Shopkeeper's dashboard: two ₹200 atta entries came in by voice (demo voice clips) | real screen recording |
| 0:34–1:06 | Customer's WhatsApp: receipt → Sahi hai / Galat hai → proof voice note → Haan, sahi hai → Pay → screenshot | real phone recording, payment screens hidden |
| 1:06–1:15 | Dashboard: the shopkeeper verifies the payment and taps Accept | real screen recording, name and UTR blurred |
| 1:15–1:19 | WhatsApp: "Gupta ji ne ₹1,650 ka payment confirm kar diya" | real phone recording |
| 1:19–1:25 | Dashboard ledger: every entry with its proof | real screen recording |
| 1:25–1:40 | Architecture + Gemini Enterprise card (state ENABLED, 6 s) | `ai/b_arch_ge.mp4` |
| 1:40–1:55 | Measured numbers + end card | `ai/c_impact_end.mp4` |

Real footage and renders stay local (`video/raw/`, `video/out/`, `video/ai/` are gitignored).

## Claims check (every claim is shown or measured)

- The customer confirms by voice at the counter; on WhatsApp they only tap buttons. The filmed entries came through the real API with demo voice clips, and the caption says so.
- Pay asks for confirmed entries only: shown (₹1,450 while one receipt is unanswered or disputed, ₹1,650 after "Haan, sahi hai").
- Payments: Gemini reads the screenshot, code checks it, the shopkeeper confirms every payment. Never "bank-verified", never "auto-accepted".
- Gemini Enterprise: the card is built from real API reads (`evidence/`). Hack2skill support confirmed the setup meets the requirement.
- 0 wrong commits / 86% / 1.27 s / ₹0.08: real-set eval of 6 Dec 2026 before fixes (`README.md`).
- Nani story: ₹12,000 asked, ₹9,500 agreed, about 90 minutes. No shop, town or shopkeeper named.

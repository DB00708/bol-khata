# Holdout 2: a fresh real-voice test set (12 new lines)

Why: the 82-clip real set was used to choose the 6 Dec fixes, so a re-run on it is optimistic.
These 12 lines are new (new amounts, items and customer pairings, same mix as the real set), so a
score on them is an honest number for the fixed system. No prompt or code changes after this set is scored.

## How to record (one voice note, about 1 minute)

1. One phone, quiet room, phone 20-30 cm from the mouth, like at the counter.
2. Read the lines below in order. **Pause 2 seconds between lines.** Do not read the ids.
3. Owner lines (N) in the shopkeeper's voice, customer lines (M) in the customer's voice (two people is best).
4. Save the file as `eval/raw/holdout2.ogg` (any audio format works: .ogg, .m4a, .mp3, .wav).
5. Run: `uv run python scripts/holdout2_pipeline.py`. It splits, aligns, scores, and updates the README and
   the impact card. If a line cannot be aligned it stops and lists it (nothing is guessed).

## The lines

| # | Id | Who | Say exactly | Expected app result |
| --- | --- | --- | --- | --- |
| 1 | N01 | Owner | Mishra ji ke khaate mein chaar sau ka sarson tel likho. | credit, Mishra ji, ₹400, sarson tel |
| 2 | M01 | Customer | Haan ji, chaar sau theek hai. | YES 400 → commit |
| 3 | N02 | Owner | Sunil Sharma ji ko pandrah sau ka chawal ka bora, udhaar. | credit, Sunil Sharma, ₹1,500, chawal |
| 4 | M02 | Customer | Nahi bhaiya, bora maine nahi liya. | NO → nothing written |
| 5 | N03 | Owner | Khan sahab, ek sau pachees ki chai patti. | credit, Khan sahab, ₹125, chai patti |
| 6 | M03 | Customer | Haan, par sau ki thi. | YES but ₹100 ≠ 125 → mismatch, no commit |
| 7 | N04 | Owner | Pinky didi ke naam pachaas ka sabun. | credit, Pinky didi, ₹50, sabun |
| 8 | M04 | Customer | Ji haan, pachaas sahi hai. | YES 50 → commit |
| 9 | N05 | Owner | Raju ne chaalis rupaye jama kar diye. | payment, Raju, ₹40 |
| 10 | N06 | Owner | Gupta aunty se teen sau mil gaye, khaate se kaato. | payment, Gupta aunty, ₹300 |
| 11 | N07 | Owner | Khan sahab ka hisaab kitna hai? | balance, Khan sahab |
| 12 | N08 | Owner | Sharma ji ka das ka namak likh do. | clarify (two Sharmas) |

Labels: `eval/holdout2_lines.csv` (same columns as `eval/script_lines.csv`, holdout = 1).
If this set is not recorded, the README quotes the before-fix real-set numbers as the official result.

# Bol Khata

**A voice ledger for kirana shops. The model proposes, code commits, and the customer's own voice is the proof.**

A shop owner holds one button and says *"Ramesh Sharma ji, do sau ka atta udhaar."* Gemini understands the Hinglish line and **proposes** the entry. The phone reads it back. The customer says *"Haan, do sau sahi hai."* Code commits the entry **only** if the customer's clip says yes **and** the amount heard equals the amount proposed. The clip is hashed (SHA-256) on upload, the entry goes into an append-only hash chain, and the customer gets a WhatsApp receipt. If a dispute comes later ("maine nahi liya"), the owner sends the customer their own confirmation as a voice note.

Built for the Hack2skill *Build with Google Gemini* hackathon, December 2026.

Hack2skill support confirmed this setup meets the Gemini Enterprise integration requirement (ADK agent on Agent Runtime, registered and ENABLED in Gemini Enterprise; email of 6 Dec 2026).

**Live:** https://bolkhata-api-ptqss34j4q-el.a.run.app (API + PWA; the PWA needs a shop token) · **Video:** https://youtu.be/tsGyKpJQsMk

![Architecture](docs/architecture.png)

## What it does

| Step | Who | What happens |
| --- | --- | --- |
| 1. Speak | Owner | Push-to-talk clip goes to `POST /v1/turns`. An ADK agent (Gemini 3.5 Flash-Lite, audio in) calls one typed tool: `propose_credit`, `propose_payment`, `get_balance`, `ask_clarification`, `send_proof` or `daily_summary`. |
| 2. Guard | Code | The policy guard checks the customer exists, re-matches the owner's own words for the name, re-parses Hindi number words ("dhai sau" = 250), applies the ₹10,000 cap. Any doubt becomes a question, never a guess ("Sharma ji" has two matches, so it asks). |
| 3. Read back | Code | The sentence is built by code from the validated proposal, not by the model. It goes back as text; the phone speaks it. |
| 4. Confirm | Customer | The customer's clip goes to the Verifier (Gemini audio): YES / NO / NONE plus the amount heard. |
| 5. Commit | Code | One Firestore transaction: the clip may back one entry only, entry `n` stores `prev_hash = hash(n-1)`, balance and outbox row are written together. A "nahi" or a different amount never commits. |
| 6. Notify | Code | Outbox worker sends the WhatsApp receipt and schedules a reminder (Cloud Tasks) with a `/pay` link that opens UPI with the amount filled. Inside WhatsApp's 24-hour window both are interactive: the receipt has **Sahi hai** / **Galat hai** buttons, the reminder a **₹… Pay karein** button; outside it the approved templates go out. |
| 7. Customer reply | Customer | Receipts speak like a person: time + item + amount ("aaj 11:37 baje ₹200 atta udhaar likha gaya"), no hash, no entry number. A tap is matched to the entry through the WhatsApp message it sat on, never by amount. **Sahi hai** → the receipt is ACKNOWLEDGED and a **₹… Pay karein** button asks for the *payable* amount only (other receipts still waiting are listed, not billed). **Galat hai** → dispute (see below). |
| 8. Pay | Customer + code | See "Payments: screenshot check" below. |
| 9. Gemini Enterprise | Owner | The same ledger as an ADK agent on **Agent Runtime**, registered in a **Gemini Enterprise** app: "Ramesh Sharma ji ka kitna baaki hai?", "reminder bhejo", "proof bhejo". |

## Numbers we measured

| Metric | Value | How measured |
| --- | --- | --- |
| Tests | **224 passed, 2 skipped** (incl. one test per row of the scenario table in `docs/FLOW.md`, and regression tests for the two live bugs of 6 Dec) | `uv run pytest -q` against the Firestore emulator (the 2 skips are live model calls, run with `RUN_LIVE=1`) |
| Wrong commits | **0** of 673 synthetic clips | NO, unclear and wrong-amount replies, end to end through the ledger |
| Entry accuracy (owner turns) | 87% (307/351), holdout 85% | synthetic set, prompt v2 |
| Verifier recall on clear YES | 80% (74/92) | synthetic set, prompt v3; a missed YES asks the customer again, it never commits wrongly |
| Clarify on ambiguous names | 49/50 | synthetic set |
| Server time per turn | p50 1.30 s, p95 1.77 s (owner); p50 1.31 s, p95 1.70 s (confirm) | eval run, server-side total |
| Model cost per confirmed entry | **₹0.05** (≈ $0.0006) | `usage` rows of the eval run, list prices |
| Real voices: server time, cost | owner p50 1.27 s, p95 1.75 s; confirm p50 1.30 s; **₹0.08 per entry** (₹99 a month at 1,200 entries, ₹92.97/$) | real-set eval, 6 Dec |
| Live end to end on Cloud Run | 10/10 checks; client round-trip p50 1.6 s; WhatsApp receipt with buttons delivered (webhook status) | `scripts/live_smoke.py`, run log in `eval/results/` |
| Live on a real phone, 6 Dec (rev 00021) | 2 × ₹200 receipts; **Sahi hai** on one → Pay asked ₹1,450 (₹200 pending not billed); **Galat hai** on the other → joined voice note + question → **Haan, sahi hai** → RESOLVED, Pay ₹1,650; Pay link opened → screenshot request 90 s later, once; chain OK | Firestore receipts/events, webhook logs |

**Eval sets.** The ship bar is set on the **real** set: our own voices at a real counter, quiet and with TV noise, plus a role-swapped holdout (clips stay in a private bucket, never in this repo). The synthetic set (690 clips, 20 Gemini TTS voices, 249 with noise) was used for development only, and the prompts were frozen before the real run so they are not tuned to it.

| Slice | Entry accuracy | Wrong commits | Verifier recall |
| --- | --- | --- | --- |
| **Real set, 82 clips, before fixes (official)** (ship bar: ≥ 90% / 0 / ≥ 87.5%) | **86%** (31/36), holdout **100%** (9/9) | **0** (incl. 2 replays, 5 noise clips) | **70%** (7/10; the 3 misses ask again, never commit) |
| Real set, regression after fixes (same set, optimistic) | 83% (30/36), holdout 100% (9/9); wrong customer 0 | 0 | 80% (8/10) |
| Real set, holdout 2 (12 new lines, after fixes) | not recorded: the official number is the before-fix real set above | | |
| Synthetic, development only | 87% | 0 | 80% |

How to read this: the official real-set number is the run **before** the 4 fixes (filler words, amount from the customer's words, "saat ya saath?" question, "ask if the name is not in the list"). The fixes were written after we saw that set's misses, so the regression row re-uses the same clips and is optimistic by construction. Its owner accuracy went down by 1 line. Fixed: a filler word in the item and a wrong customer (now 0 wrong customers). New misses: one "which Sharma?" question under the new name rule, and 2 Gemini timeouts (5 owner and 5 verifier calls timed out in that run). One wrong amount (₹7 heard for 60) became the "saat ya saath?" question: still counted as a miss, but nothing wrong is read back. No prompt was tuned after that run. `scripts/holdout2_pipeline.py` scores a fresh 12-line recording (`eval/holdout2_script.md`) and fills the holdout 2 row when one exists.

Full spec: [`docs/FLOW.md`](docs/FLOW.md) (receipts, payments, disputes, the 20 scenarios).

## Receipts: the payable amount

Each credit receipt has a state: PENDING → ACKNOWLEDGED, or DISPUTED → RESOLVED / ESCALATED → RESOLVED_BY_OWNER / REVERSED, with a `state_history` and an event row per change (time + actor), written in one transaction. **Payable = ledger balance − PENDING − DISPUTED/ESCALATED.** The Pay button and reminders ask only for the payable amount; the owner screen shows payable and total. Ledger entries are never edited.

## Payments: screenshot check

| Step | What happens |
| --- | --- |
| 1 | The customer opens the Pay link (UPI app opens with payee and amount). The open is logged once. |
| 2 | `SCREENSHOT_ASK_DELAY_S` later (Cloud Task; 90 s for a shop, 1 s in the demo) one message: "Payment ho gaya ho to UPI app ka screenshot yahan bhejein." No screenshot yet: nudges at +2 h and the next day (max 2 per link, cancelled by a screenshot or payment). |
| 3 | The customer sends the screenshot, **any time** while something is payable and a Pay link or reminder is less than 7 days old (a photo, or an image sent as a document). Gemini (image in, JSON schema out) only **reads** payee UPI id, amount, status, UTR, time. **Code** checks: payee = the shop's UPI id (or, when the app hides the UPI id, the shop's registered bank name), amount = the asked amount, status success, time within 7 days and after the oldest recent link, UTR well formed and never used before, image never used before. |
| 4 | **The owner verifies every payment.** No ledger change yet. Customer: "Shukriya Ramesh Sharma ji! Gupta ji payment check karke aapko confirm karenge." The owner sees a **Payment check** card (counter app and dashboard) with the screenshot, the read fields and the check results as hints ("✓ checks theek" or "Dekhiye: amount (₹1 vs ₹1,450)"). |
| 5 | Owner **Accept** → a PAYMENT entry (`source: owner_accepted`) and "Gupta ji ne ₹1,450 ka payment confirm kar diya. Aapka khata ab ₹0 hai. Dhanyavaad Ramesh Sharma ji!" **Reject** → "Ramesh Sharma ji, Gupta ji ko ye payment abhi account mein nahi dikha. Kripya unse ek baar baat karein." (`AUTO_ACCEPT_PAYMENTS=true` restores auto-recording with an Undo card; off by default.) |

Messages use names, never "dukaandaar" or "customer": the shopkeeper's name comes from the shop doc (`owner_name`) or the `OWNER_NAME` setting.

## Owner dashboard

`/dashboard.html` (same shop token as the counter app). Totals (kul baaki, payable, payments to verify); the verify queue with screenshots and Accept / Reject; every customer with total, payable, disputed, pending, paid and last payment; per customer the whole ledger (each entry with its receipt state and how it was recorded, reversals, payments with their screenshot) and every screenshot claim with who decided it and when. Refreshes every `PWA_POLL_MS`. On the live demo the dashboard opens read-only with no token (`DEMO_PUBLIC_SHOP`): payment screenshots, UPI id, payee name and UTR are hidden, and Accept / Reject need the shop token.

## Settings (all env, change on deploy)

| Setting | Default | Demo deploy |
| --- | --- | --- |
| `AUTO_ACCEPT_PAYMENTS` | false (owner verifies) | false |
| `OWNER_NAME` | Gupta ji (shop doc `owner_name` wins) | Gupta ji |
| `SCREENSHOT_ASK_DELAY_S` | 90 | 1 |
| `NUDGE1_DELAY_S` / `NUDGE2_DELAY_S` | 7200 / 0 (0 = next day 11:00 IST) | 120 / 300 |
| `PWA_POLL_MS` | 5000 | 1500 |
| `DEMO_PUBLIC_SHOP` | (off) | `shop_gupta`: that shop's dashboard opens read-only with no token |
| `RECENT_LINK_DAYS`, `DOUBLE_TAP_QUIET_S`, `INBOUND_MAX_ATTEMPTS`, `INBOUND_STALE_S` | 7, 120, 3, 300 | same |
| `DEMO_PAY_AMOUNT_INR` | 0 (Pay asks the full payable amount) | 0 |

Change one: `gcloud run deploy bolkhata-api --source . --region asia-south1 --update-env-vars SCREENSHOT_ASK_DELAY_S=5`.

Every customer message gets a reply. Anything not answered by a flow (or a handler error) gets "Shukriya, humein mil gaya. Gupta ji jald confirm karenge." and an owner card. Inbound messages are stored with their media id; a 5-minute sweep retries failures (max 3).

These are consistency checks on what the screenshot shows, not bank verification: a skilled fake screenshot with a fresh UTR can pass. That is why the owner verifies every payment against their own bank or UPI app; a UPI collect / PSP webhook is the next step.

## Disputes: resolved, never deleted

| Step | Who | What happens | Receipt state |
| --- | --- | --- | --- |
| 1 | Customer | Taps **Galat hai** on the receipt (or types NAHI; with several recent entries they pick one from a list) | DISPUTED: the amount leaves the *payable* balance; reminders and Pay links ask only for the payable amount |
| 2 | Code | Sends ONE voice note: the owner's clip, a 0.4 s tone, the customer's own "haan" (ffmpeg join, mono Ogg/Opus; the stored originals and their hashes in the chain are untouched), then "Ise sunkar kya ye entry sahi lagti hai?" An entry saved without the customer's voice says so ("is entry ka aapki taraf se voice confirmation nahi hai"). | |
| 3a | Customer | **Haan, sahi hai** → "aapne sahi maani" + Pay for the new payable amount | RESOLVED_BY_CUSTOMER |
| 3b | Customer | **Gupta ji se baat** (Meta caps a button title at 20 characters) → "Humne Gupta ji ko bata diya hai…" with a Pay button for the undisputed amount; the disputed amount waits for the owner | ESCALATED |
| 4a | Owner | **Aapatti** card on the Counter tab with ▶ the exchange: **Entry sahi hai** → message with the Pay button | RESOLVED_BY_OWNER |
| 4b | Owner | **Entry galat thi** → a new REVERSAL entry (next seq on the hash chain, its hashed item names the original: "#12 hataya"), balance down, "Aaj 11:37 wali ₹200 atta entry hata di gayi… Takleef ke liye maafi." | REVERSED |

Every status change is an event row (time + actor: customer, owner or system) and happens once: a double tap has one effect. WhatsApp cannot disable buttons on a sent message, so tapping another button on an answered receipt gets one line saying what was already chosen; nothing changes.

## Why

My grandmother (nani) bought her medicines on a monthly khata from the same neighbourhood chemist for about 2.5 years. She kept no record of her own; his handwritten book was the only one. Her bill was usually ₹8,000 to ₹9,000, sometimes ₹10,000. One month he asked for ₹12,000.

She disagreed, and neither side had proof. They spent about 90 minutes matching every item against her old prescriptions and agreed the real amount was ₹9,500. She paid ₹10,000, and he apologized. Nobody cheated on purpose, but the trust did not come back: from then on she kept her own notebook of every purchase.

On paper, an honest mistake and a dishonest one look the same, because nobody has proof. Bol Khata gives both sides that proof: every entry is confirmed in the customer's own voice, and a dispute replays the recording in seconds. (Real incident from the author's family; names withheld.)

## Why it is built this way

- **The model never writes money.** It can only propose; a deterministic guard and a transaction commit. Model confidence is not used as a guard (it reported 0.9 to 1.0 on every clip, noisy ones too).
- **Proof exists before the dispute.** The confirmation clip is hashed on upload and stored by hash in a private bucket. `scripts/verify_chain.py` recomputes the whole chain; `--tamper SEQ` shows an edited copy fails.
- **Exactly once, everywhere.** Every write carries an `op_id`; retries return the saved result. A hedged model call can never create two proposals. WhatsApp sends are keyed so a retry never sends twice.
- **Safe to demo.** WhatsApp sends sit behind a master switch and a hard recipient allowlist checked in code before every send.

## Run it

Needs Python 3.12, [uv](https://docs.astral.sh/uv/), the gcloud CLI, Java 21 (Firestore emulator), ffmpeg.

```bash
cp .env.example .env            # fill in your project; secrets stay in Secret Manager
uv sync
uv run pytest -q                # starts the Firestore emulator itself
uv run uvicorn app.main:app --port 8080     # API + PWA on http://localhost:8080
```

Demo shop and checks:

```bash
uv run python scripts/demo_reset.py --yes   # 8 customers, Ramesh Sharma at ₹1,250
uv run python scripts/make_shop_token.py    # shop token into Secret Manager (paste it once in the PWA)
uv run python scripts/verify_chain.py       # chain check; add --tamper 1 for the tamper demo
uv run python scripts/eval.py --help        # accuracy eval through the real flows
```

Deploy: Cloud Run (`Dockerfile`, region asia-south1) and the Gemini Enterprise agent:

```bash
cp ge_agent/agent_engine_config.example.json ge_agent/.agent_engine_config.json   # add your agent service account
uv run --with "google-cloud-aiplatform[adk,agent_engines]>=2.2,<3" \
  adk deploy agent_engine --project=<project> --region=asia-south1 ge_agent
```

## Repository map

| Path | What |
| --- | --- |
| `app/agent` | ADK owner agent, typed tools, hedged Gemini calls |
| `app/ledger` | guard, name and number parsing, hash chain, Firestore transactions |
| `app/verifier` | customer confirmation (Gemini audio) and the commit rule |
| `app/notifier` | WhatsApp Cloud API, outbox, receipts state machine, disputes, payment screenshot check (`payproof.py`), `/pay`, `/proof`, webhook |
| `app/gateway` | flows, shop auth, Gemini Enterprise agent auth |
| `ge_agent` | ADK agent for Agent Runtime + Gemini Enterprise |
| `pwa` | the phone app (plain JS) |
| `prompts` | versioned prompts (v4 live; v3 gave the official real-set numbers) |
| `scripts` | eval, demo reset, chain check, live smoke, holdout 2 pipeline, button template submit |
| `video` | demo video: HyperFrames projects for the AI parts, script, subtitles, `assemble.ps1` |
| `evidence` | Gemini Enterprise registration (API read), Agent Runtime answers, tamper demo, test run |
| `tests` | unit + emulator tests, including the unhappy paths |

## Known limits

- **Gemini Enterprise web app needs an organization account.** The agent is deployed on Agent Runtime and registered in a Gemini Enterprise app (state ENABLED), and it answers through the Agent Runtime API; using it inside the GE web app needs a Workspace or Cloud Identity user.
- **WhatsApp:** buttons (interactive messages) and the proof voice note need the 24-hour customer service window (a customer message opens it). Outside it, receipts and reminders use the approved templates without buttons; templates with the same buttons are submitted and pending approval. The approved out-of-window receipt template still contains a 12-character hash (to be removed with the new templates). Test number, one allowlisted recipient.
- **Payment screenshots are consistency checks, not bank verification.** See "Payments: screenshot check". The screenshot path is covered by automated tests (scenarios 7 to 14, 21 to 25).
- **Demo Pay amount.** The Pay button asks the full payable amount. `DEMO_PAY_AMOUNT_INR` can override it on the allowlisted demo phone only; it is 0 (off) in the deployed demo.
- **Real-voice eval:** 82 clips from 2 speakers, below the 90% owner and 87.5% verifier ship bars. Every miss asks again or returns unavailable; none wrote a wrong entry. Gemini latency spikes cause timeouts (shown as "unavailable", the owner retries).
- **Browser voice for read-back.** Gemini TTS missed the 0.8 s budget on new sentences, so the phone's own Hindi voice speaks the read-back (fixed sentences use cached Gemini TTS).
## Next steps

- **Part payments:** let the customer choose an amount ("₹500 abhi, baaki baad mein") instead of the full payable amount.
- **UPI collect / PSP webhook** so a payment is confirmed by the bank, not by a screenshot.
- **Model Armor** screening of model inputs and outputs.
- **Button templates outside the 24-hour window** (`udhaar_receipt_btn_hi`, `udhaar_reminder_btn_hi`, submitted 6 Dec, pending) and a proof template with the `/proof` link.
- More real voices (more speakers, real shop noise) before raising the ship bar claims.
- Multi-shop onboarding and the owner's own WhatsApp Business number.

## License

Apache-2.0. See [LICENSE](LICENSE).

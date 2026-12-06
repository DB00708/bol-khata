# Hack2skill form: text for each field

Copy each block into the matching field. I could not open the form (it needs your login), so the character
limits are not checked. Each field has a short version if the form is strict.

## Gemini Enterprise requirement (put in any notes field)

Hack2skill support confirmed this setup meets the Gemini Enterprise integration requirement (ADK agent on Agent Runtime, registered and ENABLED in Gemini Enterprise; email of 6 Dec 2026).

## Project title

Bol Khata

## One-liner (≤ 100 characters)

A Hinglish voice ledger for kirana shops: the model proposes, code commits, the customer's voice is proof.

Short (≤ 60): Voice udhaar ledger where the customer's own voice is the proof.

## Problem statement / description (about 1,400 characters)

Every kirana shop in India runs on udhaar (credit) written in a paper copy. Every month someone says "maine nahi liya" (I never took that), and the copy is only the owner's own handwriting.

Bol Khata turns the entry into a two-voice agreement. The owner holds one button and speaks in Hinglish: "Ramesh Sharma ji, do sau ka atta udhaar." A Gemini agent (ADK, audio in) proposes the entry with typed tools. Deterministic code checks the customer, re-parses Hindi number words, and asks instead of guessing ("Sharma ji" has two matches; "saat ya saath?"). The phone reads the entry back. The customer answers in their own voice ("Haan, do sau sahi hai"). A second Gemini call checks that reply, and code commits only if it is a yes with the exact amount. The clip is hashed on upload, the entry joins an append-only hash chain in Firestore, and the customer gets a WhatsApp receipt with "Sahi hai" / "Galat hai" buttons. "Galat hai" takes the amount out of the payable balance and sends back the whole exchange (owner's words, then the customer's own "haan") as one voice note; the customer can then accept it or ask the shop, and a wrong entry is reversed by a new chained entry, never deleted. "Sahi hai" offers a UPI Pay button for the confirmed amount only; after paying, the customer sends the UPI screenshot, Gemini reads it and code checks payee, amount, time and a fresh UTR; the shopkeeper verifies every payment on a dashboard (screenshot, fields, check hints, Accept / Reject), and the customer hears back by name: "Gupta ji ne ₹1,450 ka payment confirm kar diya." The same ledger runs as an ADK agent on Agent Runtime, registered in Gemini Enterprise.

Measured on 82 real voice clips: 0 wrong commits, 1.27 s server time per turn (median), ₹0.08 model cost per entry, 86% entry accuracy (every entry is read back before it is saved). 224 automated tests, including one per row of the scenario table.

Short (about 500 characters):
Paper udhaar copies cause "maine nahi liya" disputes. Bol Khata: the owner speaks the entry in Hinglish, a Gemini agent proposes it, code checks it, and the customer confirms in their own voice. Code commits only on a yes with the exact amount; the clip is hashed into an append-only chain and the customer gets a WhatsApp receipt with buttons. "Galat hai" returns the customer's own voice note. Measured on real voices: 0 wrong commits, 1.27 s per turn, ₹0.08 per entry.

## Prototype brief

My grandmother bought medicines on a monthly khata from the same chemist for 2.5 years. One month he asked for ₹12,000. Neither side had proof. After 90 minutes of matching old prescriptions, they agreed on ₹9,500. Nobody cheated, but the trust broke. Bol Khata gives both sides proof.

Bol Khata is a voice udhaar ledger on WhatsApp for kirana shops, chemists and dairies. It is live on Cloud Run.
- The shopkeeper speaks the entry in Hinglish. A Gemini ADK agent (audio in, typed tools) proposes it. Code checks the customer and amount, and reads the entry back. If anything is unclear, it asks instead of guessing.
- The customer confirms in their own voice. A second Gemini call hears yes or no and the amount. Code commits the entry only on a yes with the exact amount, into an append-only, hash-chained Firestore ledger.
- The customer gets a WhatsApp receipt with Sahi hai / Galat hai. Only confirmed entries are billed, through a UPI Pay button. Gemini reads the payment screenshot, code checks payee, amount, time and UTR, and the shopkeeper confirms it.
- Galat hai sends back both original voice clips as one voice note. A wrong entry is reversed by a new entry, never deleted.
- The same ledger runs as an ADK agent on Agent Runtime, registered in Gemini Enterprise.

Measured on 82 real voice clips: 0 wrong commits, 86% entry accuracy (every entry is read back first), 1.27 s per turn, ₹0.08 per entry.

Short: A real khata dispute in my family took 90 minutes and broke years of trust because nobody had proof. Bol Khata is a voice udhaar ledger on WhatsApp: the shopkeeper speaks the entry, Gemini proposes it, the customer confirms in their own voice, and code commits it to an append-only ledger. Disputes replay both voices in seconds. Real voices: 0 wrong commits, 86% accuracy, ₹0.08 per entry.

## Build journey

- **It started with my nani.** A ₹12,000 bill that should have been ₹9,500 took 90 minutes to settle and ended a 2.5-year relationship with her chemist. The design rule came from that: the customer's own voice must be the proof, and nothing is ever erased.
- **The model proposes, code commits.** Early on we decided Gemini would never write to the ledger. It proposes an entry through typed tools; deterministic code checks names, re-parses Hindi number words and applies limits. Wrong commits stayed at 0 through every test run.
- **Real voices found real bugs.** 690 synthetic Gemini TTS clips looked fine. 82 clips we recorded ourselves at a counter showed filler words leaking into items, "saat" vs "saath" (7 vs 60), and a wrong customer on an unclear name. We kept the before-fix score (86%) as the official number and changed each case to ask instead of guess.
- **Gemini Enterprise without an organization.** The GE web app needs a Workspace or Cloud Identity user. We deployed the ADK agent on Agent Runtime and registered it in Gemini Enterprise (ENABLED). Hack2skill support confirmed this meets the requirement.
- **Testing on a real phone redesigned the flow.** The Pay button asked for unconfirmed entries, "Maine pay kar diya" appeared before any payment, and messages showed hashes. We wrote a flow spec (`docs/FLOW.md`): bill only confirmed entries, check payment screenshots in code with the shopkeeper confirming, speak to people by name, and replay the recording on a dispute. Each of its 20 scenarios has an automated test (224 tests pass).

Short: A 90-minute khata dispute in my family set the rule: the customer's voice is the proof and nothing is erased. Gemini proposes, code commits (0 wrong commits throughout). Our own 82 real recordings exposed bugs synthetic data hid (filler words, "saat" vs "saath"); we kept the before-fix 86% as official and made each case ask instead of guess. Real-phone testing reshaped payments and disputes into a 20-scenario spec, all tested.

## Technologies used

Gemini 3.5 Flash-Lite (audio and image understanding), Gemini 3.8 Flash (fallback), Gemini TTS, Agent Development Kit (ADK), Vertex AI Agent Runtime, Gemini Enterprise, Cloud Run, Firestore, Cloud Storage, Cloud Tasks, Cloud Scheduler, Secret Manager, WhatsApp Cloud API, Python 3.12, FastAPI, PWA (plain JavaScript).

## Google AI / Gemini usage (if asked separately)

- Owner turn: ADK agent on Gemini 3.5 Flash-Lite with audio input and 6 typed tools; one model call per turn, hedged.
- Customer confirmation: a separate Gemini audio call returns YES / NO / NONE and the amount heard; code decides.
- Payment screenshot: Gemini reads payee, amount, status, UTR and time into a JSON schema; code runs the checks.
- Gemini Enterprise: the ledger as an ADK agent on Agent Runtime (asia-south1), registered and ENABLED in a Gemini Enterprise app.
- Gemini TTS for fixed sentences (cached); Gemini was also used to build the 690-clip synthetic eval set.

## Live prototype URL

https://bolkhata-api-ptqss34j4q-el.a.run.app

Note for judges (if there is a notes field): The PWA needs a shop token, and WhatsApp messages go to one allowlisted test number. The video shows the full flow; a judge token is available on request.

## GitHub repository URL

https://github.com/DB00708/bol-khata   (public)

## Demo video URL

VIDEO_URL   (YouTube, Unlisted or Public; also replace VIDEO_URL in README.md)

## Architecture image (if asked)

`docs/architecture.png`. Impact card: `docs/impact_card.png`. Gemini Enterprise evidence: `evidence/ge_card.png`.

## Team

Divyansh Bhatia. Add teammates here if the form asks (the two people on camera are cast, not necessarily team).

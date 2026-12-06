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

Bol Khata is a working prototype of a voice udhaar ledger for kirana shops, live on Cloud Run.
The owner speaks an entry in Hinglish; a Gemini ADK agent proposes it with typed tools; code checks it; the phone reads it back; the customer confirms in their own voice; code commits it to a hash-chained Firestore ledger.
The customer gets a WhatsApp receipt with Sahi hai / Galat hai. Sahi hai bills only confirmed entries through a UPI Pay button; the UPI screenshot is read by Gemini and checked by code (consistency checks, not bank verification), and the shopkeeper confirms every payment on the owner dashboard.
Galat hai sends back the recorded exchange as one voice note; the customer accepts it or escalates, and the owner confirms or reverses with a new chained entry. Nothing is ever deleted.
The same ledger runs as an ADK agent on Agent Runtime, registered in Gemini Enterprise. Measured on 82 real voice clips: 0 wrong commits, 1.27 s per turn, ₹0.08 per entry.

## Build journey

- **Real voices found real bugs.** The synthetic set (690 Gemini TTS clips) looked fine; our own 82 recorded clips at a counter did not. They showed filler words leaking into items, "saat" vs "saath" (7 vs 60), and a wrong customer on an unclear name. We kept the before-fix number as the official one (86%) and fixed each case so it asks instead of guessing. Wrong commits stayed at 0 throughout.
- **Gemini Enterprise and an org rule.** The GE web app needs a Workspace or Cloud Identity user, which a personal account cannot create. We deployed the ADK agent on Agent Runtime and registered it in Gemini Enterprise (state ENABLED). Hack2skill support confirmed that this meets the integration requirement when the video and docs show the architecture, the registration and the agent flow.
- **Live testing redesigned disputes and payments.** On a real phone we saw three problems. The Pay button asked for the full balance, including entries the customer had not confirmed. "Maine pay kar diya" appeared before any payment. Messages showed hashes and entry numbers. We rewrote the flow as a spec (`docs/FLOW.md`): receipts with states, payable = confirmed entries only, a screenshot request right after the Pay link opens, code checks on the screenshot, the shopkeeper verifying every payment, messages that use names ("Gupta ji", "Ramesh ji") instead of "dukaandaar" and "customer", and disputes that replay the recorded exchange. Each of its 20 scenarios has an automated test.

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

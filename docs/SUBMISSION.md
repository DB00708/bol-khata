# Hack2skill form: text for each field

Copy each block into the matching field. I could not open the form (it needs your login), so the character
limits are not checked. Each field has a short version if the form is strict.

## Project title

Bol Khata

## One-liner (≤ 100 characters)

A Hinglish voice ledger for kirana shops: the model proposes, code commits, the customer's voice is proof.

Short (≤ 60): Voice udhaar ledger where the customer's own voice is the proof.

## Problem statement / description (about 1,400 characters)

Every kirana shop in India runs on udhaar (credit) written in a paper copy. Every month someone says "maine nahi liya" (I never took that), and the copy is only the owner's own handwriting.

Bol Khata turns the entry into a two-voice agreement. The owner holds one button and speaks in Hinglish: "Ramesh Sharma ji, do sau ka atta udhaar." A Gemini agent (ADK, audio in) proposes the entry with typed tools. Deterministic code checks the customer, re-parses Hindi number words, and asks instead of guessing ("Sharma ji" has two matches; "saat ya saath?"). The phone reads the entry back. The customer answers in their own voice ("Haan, do sau sahi hai"). A second Gemini call checks that reply, and code commits only if it is a yes with the exact amount. The clip is hashed on upload, the entry joins an append-only hash chain in Firestore, and the customer gets a WhatsApp receipt with "Sahi hai" / "Galat hai" buttons. "Galat hai" marks the entry disputed and sends the customer their own confirmation back as a voice note. "Sahi hai" offers a UPI Pay button; a "Maine pay kar diya" claim waits for the owner's confirmation. The same ledger runs as an ADK agent on Agent Runtime, registered in Gemini Enterprise.

Measured on 82 real voice clips: 0 wrong commits, 1.27 s server time per turn (median), ₹0.08 model cost per entry, 86% entry accuracy (every entry is read back before it is saved). 192 automated tests.

Short (about 500 characters):
Paper udhaar copies cause "maine nahi liya" disputes. Bol Khata: the owner speaks the entry in Hinglish, a Gemini agent proposes it, code checks it, and the customer confirms in their own voice. Code commits only on a yes with the exact amount; the clip is hashed into an append-only chain and the customer gets a WhatsApp receipt with buttons. "Galat hai" returns the customer's own voice note. Measured on real voices: 0 wrong commits, 1.27 s per turn, ₹0.08 per entry.

## Technologies used

Gemini 3.5 Flash-Lite (audio understanding), Gemini 3.8 Flash (fallback), Gemini TTS, Agent Development Kit (ADK), Vertex AI Agent Runtime, Gemini Enterprise, Cloud Run, Firestore, Cloud Storage, Cloud Tasks, Cloud Scheduler, Secret Manager, WhatsApp Cloud API, Python 3.12, FastAPI, PWA (plain JavaScript).

## Google AI / Gemini usage (if asked separately)

- Owner turn: ADK agent on Gemini 3.5 Flash-Lite with audio input and 6 typed tools; one model call per turn, hedged.
- Customer confirmation: a separate Gemini audio call returns YES / NO / NONE and the amount heard; code decides.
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

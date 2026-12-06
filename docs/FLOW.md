# Bol Khata: customer flows on WhatsApp (receipt, payment, dispute)

Version 1.2 · 6 Dec 2026 (v1.2: the owner verifies every payment, names instead of "dukaandaar", owner dashboard, demo timers as settings) · Status: **built**

This document is the single spec for everything the customer sees on WhatsApp after an entry is saved at the counter, and everything the owner sees about it in the app. Where it differs from older notes in STATUS.md, this file wins.

---

## 1. Principles (the rules every flow obeys)

1. **The model proposes, code commits.** No WhatsApp reply from a customer can change the ledger by itself. Only code, after its checks or after the owner decides, writes an entry.
2. **The ledger is append-only.** A wrong entry is never edited or deleted. It is cancelled by a new REVERSAL entry that points to it.
3. **Bill only what the customer agreed to.** The amount on any Pay button counts only entries the customer has acknowledged, never unanswered or disputed ones.
4. **One entry, one exact context.** Every receipt maps to exactly one entry through the WhatsApp message id. A button tap always acts on the entry of the message it was tapped on, never "the latest ₹200".
5. **Proof is the whole exchange.** Proof for an entry = what the shopkeeper said + what the customer confirmed, for that entry, in order.
6. **The owner always has the final say.** The system collects the payment screenshot and checks it, but **never records a payment by itself**: the owner verifies every one (B4). Anything the owner accepts by mistake can be undone with a reversal.
7. **Talk like people who know each other.** Messages use names, never "dukaandaar" or "customer": the customer is "Ramesh Sharma ji", the shopkeeper is "Gupta ji" (shop doc `owner_name`, else the `OWNER_NAME` setting).
8. **Talk like a shop, not a machine.** No hashes, no "Entry #N", no jargon in customer messages. Identify entries by **time + item + amount**. Hashes stay in the app, the proof page and the logs.
9. **Idempotent everywhere.** A double tap, a repeated webhook or a retry produces exactly one effect.
10. **Per customer, any number of customers.** The customer is resolved from the sender's phone number. Flows for different customers never share state. (In the demo, the allowlist still limits real sends to one test number.)

---

## 2. Terms

| Term | Meaning |
|---|---|
| **Entry** | One committed ledger row (CREDIT, PAYMENT or REVERSAL), hash-chained. |
| **Receipt** | The WhatsApp message sent after a CREDIT entry is committed. |
| **Receipt state** | PENDING (no answer yet), ACKNOWLEDGED (customer said Sahi hai), DISPUTED, ESCALATED, RESOLVED_BY_CUSTOMER, RESOLVED_BY_OWNER, REVERSED. |
| **Payable balance** | Opening balance + ACKNOWLEDGED and RESOLVED credits − payments − reversals. **Excludes PENDING and DISPUTED/ESCALATED amounts.** |
| **Total balance** | Everything committed, regardless of receipt state. Shown to the owner, never billed to the customer. |
| **24 h window** | Meta's customer-service window, open for 24 h after the customer's last message. Inside it: free text and interactive buttons. Outside it: approved templates only. |

---

## 3. Big picture

```mermaid
flowchart TD
    A[Entry committed at counter] --> B[Receipt to customer<br/>time + item + amount + total<br/>buttons: Sahi hai / Galat hai]
    B -->|Sahi hai| C[Receipt ACKNOWLEDGED<br/>thank-you + Pay button<br/>for PAYABLE amount only]
    B -->|Galat hai| D[Receipt DISPUTED<br/>amount held aside<br/>send proof exchange]
    B -->|no answer| P[Stays PENDING<br/>listed, never billed]
    C -->|taps Pay| E[/pay page opened<br/>event logged/]
    E -->|90 s later| F[Ask for UPI screenshot<br/>button: Maine pay kar diya]
    F -->|screenshot| G{Code checks pass?}
    G --> H[No ledger change<br/>Gupta ji payment check karke confirm karenge<br/>owner card: checks as hints]
    H -->|owner Accept| I[PAYMENT entry<br/>Gupta ji ne ₹X ka payment confirm kar diya]
    D --> J{After hearing proof}
    J -->|Haan, sahi hai| K[RESOLVED_BY_CUSTOMER<br/>new receipt, amount back in payable]
    J -->|Gupta ji se baat| L[ESCALATED<br/>polite message<br/>owner card]
    L -->|owner: Entry sahi hai| M[RESOLVED_BY_OWNER<br/>receipt to customer]
    L -->|owner: Entry galat thi| N[REVERSAL entry<br/>receipt with lower balance]
```

---

## 4. Flow A: receipt and acknowledgement

**Trigger:** a CREDIT entry is committed at the counter (customer already confirmed by voice).

**Receipt message (inside window, interactive):**
> Namaste Ramesh Sharma ji, aaj 11:37 baje Gupta Kirana mein ₹200 atta udhaar likha gaya. Kul baaki ₹1,450.
> [Sahi hai] [Galat hai]

Outside the window: the approved `udhaar_receipt_hi` template (no buttons until the new button templates are approved; customer can type NAHI).

### A1. Customer taps **Sahi hai**
1. Resolve the entry from the button's context message id.
2. Receipt state → ACKNOWLEDGED (once; repeat taps do nothing).
3. Compute **payable** (section 2).
4. Send:
   > Dhanyavaad Ramesh Sharma ji, aaj 11:37 wali ₹200 atta entry confirm ho gayi. Abhi ₹1,450 baaki hai.
   > [₹1,450 Pay karein]
5. If other receipts are still PENDING, add one line, and do **not** include them in the amount:
   > Aaj 11:42 wali ₹200 atta entry ka jawab abhi baaki hai.

### A2. Customer types instead of tapping
- "haan", "sahi", "theek hai", "ok" → same as A1, **only if exactly one receipt is PENDING**. If several, send a reply list of the pending receipts (time · item · ₹) and act on the one picked.
- "nahi", "galat", "NAHI" → Flow C with the same disambiguation.

### A3. No answer
- Receipt stays PENDING. It is listed in later messages but never billed.
- Reminders bill payable only, and mention pending entries in one line.

---

## 5. Flow B: payment by UPI with screenshot check

### B1. Pay button
- The **[₹X Pay karein]** button opens `https://<api>/pay/{token}` which redirects to `upi://pay?pa=<shop VPA>&am=X&tn=BolKhata`.
- Opening the page logs `pay_link_opened` (customer, amount, time).
- **Nothing else is sent at the same time.** In particular, "Maine pay kar diya" is never sent before the link is opened.

### B2. Screenshot request
- A Cloud Task fires `SCREENSHOT_ASK_DELAY_S` after `pay_link_opened` (90 s for a real shop; 1 s in the demo deploy) and sends:
  > Payment ho gaya ho to UPI app ka screenshot yahan bhejein.
  > [Maine pay kar diya]
- Tapping [Maine pay kar diya] without an image → reply: "Kripya UPI app ka payment screenshot bhejein." Every tap gets this reply, also a late or repeated one; a double tap on the same message within 10 minutes gets it once. (Live bug 6 Dec 13:11: a later tap got no reply.)
- **Rev. 6 Dec:** a screenshot is accepted **any time** the customer has a payable balance and a Pay link or reminder from the **last 7 days**, not only within a fixed time of opening the link. (Live bug 6 Dec 15:37: a screenshot after a demo reset was ignored silently.) The reply goes within seconds of the image arriving; the WhatsApp webhook is push, so nothing polls.
- No payable balance, or no Pay link in 7 days → owner review (B5) with the reply "Shukriya, humein mil gaya. Gupta ji jald confirm karenge."
- A screenshot sent as a document: an image document is treated like a photo; a PDF or other file gets "Kripya payment ka screenshot photo ki tarah bhejein (document nahi)."

### B2a. Nudges when no screenshot arrives
- After a link open, at most **2 nudges per Pay link**: one **2 h** later (`NUDGE1_DELAY_S`), one the **next day at 11:00 IST** (`NUDGE2_DELAY_S`, 0 = this rule). The demo deploy uses 120 s and 300 s.
- Inside the 24 h window: "Namaste {name} ji, payment ho gaya ho to UPI app ka screenshot yahan bhejein. Abhi ₹X baaki hai." + [₹X Pay karein]. Outside it: the approved reminder template with the same link.
- A nudge sends nothing if a screenshot or a PAYMENT arrived after the link was opened, or nothing is payable (that is the cancel).

### B3. Screenshot checks
1. Download the image via the Graph API, store it privately (hash-named).
2. One Gemini vision call with a JSON schema extracts: `payee_vpa`, `payee_name`, `amount_inr`, `status`, `utr_or_txn_id`, `datetime`, `app`.
3. **Code** runs the checks. The model only reads; it never decides.

| Check | Pass when |
|---|---|
| Status | success / completed / paid |
| Payee | `payee_vpa` equals the shop's UPI VPA (normalized). If the app shows no UPI id (e.g. CRED shows only the payee's bank-registered name), the name must equal one registered on the shop (`payee_bank_names`). A different UPI id always fails. |
| Amount | equals the amount of one of the customer's Pay links from the last 7 days |
| Time | within 7 days, not in the future, and after the oldest of those Pay links was created |
| Transaction id | plausible format (UPI UTR: 12 digits) and **never used before** for this shop |
| Image | same image hash never used before |

### B4. The owner verifies every payment (v1.2, user decision 6 Dec)
The system collects and checks; the shopkeeper confirms. Every screenshot, also one that passes all checks, goes to the owner.
1. **No ledger change** yet.
2. Customer:
   > Shukriya Ramesh Sharma ji! Gupta ji payment check karke aapko confirm karenge.
3. Owner card (counter app and dashboard) with the image, the read fields and the check results as **hints**: "✓ checks theek: UPI id, amount, time, naya UTR", or "Dekhiye: amount (₹1 vs ₹1,450)". **[Accept] [Reject]**.
   - Accept → PAYMENT entry (`source = owner_accepted`) for the screenshot amount; the UTR and image are marked used. Customer:
     > Gupta ji ne ₹1,450 ka payment confirm kar diya. Aapka khata ab ₹0 hai. Dhanyavaad Ramesh Sharma ji!
   - Reject → customer: "Ramesh Sharma ji, Gupta ji ko ye payment abhi account mein nahi dikha. Kripya unse ek baar baat karein."

### B5. Optional auto-accept (off)
`AUTO_ACCEPT_PAYMENTS=true` restores the v1.1 path: all checks pass → PAYMENT entry (`screenshot_verified`), "Payment mil gaya…", and an owner card with **[Undo]** (a REVERSAL entry; customer: "Maaf kijiye Ramesh Sharma ji, … Gupta ji aapse baat karenge."). Off by default and in the demo.

### B7. Every inbound message gets a reply
- Any message from a customer that nothing else answers (a stale button from before a reset, "Hi", a tap with no effect that is not a double tap) gets "Shukriya, humein mil gaya. Gupta ji jald confirm karenge." and an owner card with what they sent ([Theek hai] closes it).
- If handling a message fails: the same reply at once, an owner card "Customer ka message process nahi hua: …", and the message stays stored with its media id.

### B8. Reliability sweep
- Cloud Scheduler calls the sweep every 5 minutes (with the outbox sweep). It processes again any inbound message left FAILED, or PROCESSING for over 5 minutes. Every effect is keyed, so a second run changes nothing twice. At most 3 tries; then the message is DEAD and the owner card stays.

### B6. Honesty about limits
Screenshot checks are **consistency checks, not bank verification**. A carefully edited screenshot can pass. That is why the owner verifies every payment against their own bank or UPI app. Real verification (a UPI collect request or a payment-gateway webhook) is a listed next step. Never call it "bank-verified".

```mermaid
sequenceDiagram
    participant C as Customer (WhatsApp)
    participant API as Bol Khata API
    participant G as Gemini (vision)
    participant O as Owner app
    C->>API: taps [₹1,450 Pay karein] → /pay/{token}
    API-->>C: redirect to UPI app
    API->>API: log pay_link_opened, screenshot ask after SCREENSHOT_ASK_DELAY_S, 2 nudges
    API->>C: "Payment ho gaya ho to screenshot bhejein" [Maine pay kar diya]
    C->>API: screenshot image
    API->>G: extract payee, amount, status, UTR, time
    G-->>API: JSON fields
    API->>API: code checks (payee, amount, time, UTR unique, image unique)
    API->>C: "Gupta ji payment check karke confirm karenge"
    API->>O: card: image, fields, check hints [Accept] [Reject]
    O->>API: Accept (after checking the bank app)
    API->>API: PAYMENT entry (hash chain)
    API->>C: "Gupta ji ne ₹1,450 ka payment confirm kar diya… khata ₹0"
```

---

## 6. Flow C: dispute with proof, resolve or escalate

### C1. Customer taps **Galat hai** (or types NAHI, with disambiguation)
1. Resolve the exact entry from the context message id.
2. Receipt state → DISPUTED. **No ledger change.** The amount leaves payable: "Kul baaki ₹1,250 (₹200 vivaad mein)".
3. Send **one voice note** = shopkeeper's clip + 0.4 s tone + customer's clip, for that entry (ffmpeg join → mono OGG/Opus; originals untouched).
4. Caption:
   > Aaj 11:37 baje Gupta ji ne kaha "₹200, atta, Ramesh Sharma ji", aur aapne confirm kiya tha. Ise sunkar kya ye entry sahi lagti hai?
   > [Haan, sahi hai] [Gupta ji se baat]
5. Entry saved without customer voice → send the shopkeeper's clip + "Is entry ka aapki taraf se voice confirmation nahi hai." and the same two buttons.
6. A clip is only ever sent to the customer it belongs to.

### C2. After proof: **Haan, sahi hai**
- State → RESOLVED_BY_CUSTOMER; the amount is back in payable.
- New receipt:
  > Shukriya Ramesh Sharma ji, aaj 11:37 wali ₹200 atta entry aapne sahi maani. Abhi ₹1,450 baaki hai.
  > [₹1,450 Pay karein]

### C3. After proof: **Gupta ji se baat**
- State → ESCALATED. Customer:
  > Koi baat nahi. Humne Gupta ji ko bata diya hai, wo jald aapse baat karenge. Tab tak ye ₹200 aapke baaki mein nahi joda gaya hai. Baaki ₹1,250 abhi de sakte hain.
  > [₹1,250 Pay karein]
- **Rev. 6 Dec:** the disputed amount waits for the owner, but the undisputed amount is billed now (Pay button for the payable amount; no button if nothing is payable).
- No further flow messages until the owner acts. WhatsApp cannot disable buttons on a sent message, so a later tap on another button of an answered receipt gets one line saying what was already chosen (e.g. "Aaj 11:37 wali ₹200 atta entry dukaan ko bhej di gayi hai. Dukaandaar jald aapse baat karenge."). A double tap of the same button within 2 minutes stays quiet.
- Owner app card: "Ramesh Sharma ji ko aaj 11:37 wali ₹200 atta entry par aapatti hai. Baat karke theek karein." With ▶ the joined exchange and:
  - **[Entry sahi hai]** → RESOLVED_BY_OWNER → customer: "Gupta ji se baat ke baad aaj 11:37 wali ₹200 atta entry sahi maani gayi. Abhi ₹1,450 baaki hai." + Pay button.
  - **[Entry galat thi]** → REVERSAL entry (new seq, references the original) → customer: "Aaj 11:37 wali ₹200 atta entry hata di gayi. Abhi ₹1,250 baaki hai. Takleef ke liye maafi."

```mermaid
stateDiagram-v2
    [*] --> PENDING: receipt sent
    PENDING --> ACKNOWLEDGED: Sahi hai
    PENDING --> DISPUTED: Galat hai
    DISPUTED --> RESOLVED_BY_CUSTOMER: after proof, Haan sahi hai
    DISPUTED --> ESCALATED: after proof, Gupta ji se baat
    ESCALATED --> RESOLVED_BY_OWNER: owner, Entry sahi hai
    ESCALATED --> REVERSED: owner, Entry galat thi (REVERSAL entry)
    ACKNOWLEDGED --> [*]
    RESOLVED_BY_CUSTOMER --> [*]
    RESOLVED_BY_OWNER --> [*]
    REVERSED --> [*]
```

---

## 7. Scenario table (each row needs a test)

| # | Scenario | Expected result |
|---|---|---|
| 1 | Two ₹200 receipts; customer taps Sahi hai on the first only | Pay = total including the first only; the second listed as pending, not billed |
| 2 | Five identical ₹200 entries; Galat hai on the 4th receipt | Only the 4th becomes DISPUTED; proof is the 4th's exchange |
| 3 | Customer types "nahi" with 3 pending receipts | Reply list of the 3; only the picked one disputed |
| 4 | Galat hai → proof → Haan, sahi hai | RESOLVED_BY_CUSTOMER; new receipt; amount back in payable |
| 5 | Galat hai → proof → Gupta ji se baat → owner Entry galat thi | REVERSAL entry; verify_chain OK; payable lower; customer apology |
| 6 | Galat hai → proof → Gupta ji se baat → owner Entry sahi hai | RESOLVED_BY_OWNER; receipt with Pay button |
| 7 | Pay link never opened | No screenshot request is sent (a screenshot sent anyway is still accepted, B2 rev.) |
| 8 | Pay link opened | Screenshot request arrives `SCREENSHOT_ASK_DELAY_S` later, once |
| 9 | Screenshot: right payee, right amount, success, new UTR | No ledger change; owner card "checks theek"; owner Accept → PAYMENT + "Gupta ji ne … confirm kar diya" (auto-accept setting: PAYMENT + Undo card) |
| 10 | Screenshot: ₹1 instead of ₹1,450 | No ledger change; "Gupta ji payment check karke confirm karenge"; owner card shows the amount mismatch |
| 11 | Screenshot: wrong payee VPA | Owner review |
| 12 | Same screenshot sent twice / same UTR reused | Second one goes to owner review as a reuse |
| 13 | Screenshot unreadable | Owner review |
| 14 | Owner taps Undo on an auto-accepted payment (auto-accept setting only) | REVERSAL entry; customer told politely |
| 15 | Double tap on any button | Exactly one effect and one reply |
| 16 | Two customers act at the same time | No state mixes; each resolved by phone |
| 17 | Outside the 24 h window | Approved templates only; no interactive buttons; typed NAHI still works |
| 18 | Any customer message | No hash, no "Entry #N"; time + item + amount only |
| 19 | Entry saved without customer proof, then disputed | Shopkeeper clip + "no voice confirmation" text + the two buttons |
| 20 | Non-allowlisted number (demo) | No send, ever |
| 21 | Late or repeated "Maine pay kar diya" tap (live bug 13:11) | Reply every time; double tap once |
| 22 | Screenshot after a demo reset / with no recent link (live bug 15:37) | Reply + owner review card, never silent |
| 23 | Screenshot 3 days after a link that was never opened | Accepted (payable balance + link within 7 days) |
| 24 | Handler error | Polite reply + owner card now; sweep retries, max 3, then DEAD |
| 26 | Tap another button on a receipt already answered (buttons cannot be disabled) | One line naming the earlier choice; state unchanged; double tap quiet |
| 27 | Customer escalates a ₹200 entry with ₹1,250 undisputed | Escalation message carries [₹1,250 Pay karein] |
| 25 | No screenshot after a link open | Nudges at +2 h and next day; cancelled by a screenshot or payment; max 2 |

---

## 8. Owner app (PWA) summary

| Card | When | Actions |
|---|---|---|
| Aapatti (dispute) | Receipt ESCALATED | ▶ exchange · [Entry sahi hai] · [Entry galat thi] |
| Payment check | Every screenshot | View image + fields + check hints · [Accept] · [Reject] |
| Payment verified | Auto-accept setting only | View image + fields · [Undo] |
| Khata line | Always | Each entry shows its receipt state: pending, confirmed, vivaad mein, resolved, hata di gayi |

Totals on the owner screen show both **total** and **payable**.

**Owner dashboard** (`/dashboard.html`, same shop token): totals (kul baaki, payable, to verify), the verify queue with screenshots and Accept / Reject, every customer (total, payable, disputed, pending, paid, last payment), and per customer the whole ledger (entries with receipt state and how each was recorded, reversals, payments with their screenshot) plus every screenshot claim with who decided it and when. It refreshes every `PWA_POLL_MS` (1.5 s in the demo).

**Settings** (env, change with `gcloud run deploy … --update-env-vars`): `AUTO_ACCEPT_PAYMENTS` (false), `OWNER_NAME` (Gupta ji), `SCREENSHOT_ASK_DELAY_S` (90), `NUDGE1_DELAY_S` (7200), `NUDGE2_DELAY_S` (0 = next day 11:00), `RECENT_LINK_DAYS` (7), `DOUBLE_TAP_QUIET_S` (120), `INBOUND_MAX_ATTEMPTS` (3), `INBOUND_STALE_S` (300), `PWA_POLL_MS` (5000), `DEMO_PAY_AMOUNT_INR` (0 = the full payable amount).

---

## 9. Data and events (high level)

- `entries/{seq}`: unchanged ledger rows; new types PAYMENT (`source`: counter | screenshot_verified | owner_accepted) and REVERSAL (`reverses`: seq).
- `receipts/{entry_seq}`: `wamid`, `state`, `state_history[]` (time, actor, from → to).
- `pay_links/{token}`: customer, amount, created, opened_at.
- `payment_claims/{id}`: customer, image_hash, extracted fields, check results, decision, decided_by.
- `used_utrs/{shop}/{utr}` and `used_images/{shop}/{hash}`: reuse guards.
- Every state change is an event row with time + actor (customer / owner / system), written in the same transaction as the change.

---

## 10. Out of scope today

- Real bank or payment-gateway verification (next step).
- Partial payments without owner review.
- Interactive buttons outside the 24 h window (waits for template approval).
- Changing anything at the counter flow (voice entry, read-back, Verifier). These stay as they are.

# Recording guide: the four real takes

You record 4 short takes (takes 3 and 4 are one action; the screenshot request comes 1 s after the Pay tap). Everything else is built. Total hands-on time: about 30 minutes.
Cloud Run already runs with **min-instances 1**, so there is no cold start. Nothing to change on the server.

## 1. Setup (once, 10 minutes)

**Choose one capture setup.**

| Setup | Use when | Output |
| --- | --- | --- |
| **A. PC capture (recommended)** | You can mirror the owner's phone on the laptop | One landscape video per take: phone mirror on the left, WhatsApp Web on the right |
| B. Phone screen-record | Mirroring is not available | One portrait video per take; `assemble.ps1` centres it on the cream background |

**Setup A: PC capture**
1. Mirror Cutie's phone on the laptop (Windows Phone Link "Apps / screen", or any mirroring tool you already have).
2. Open WhatsApp Web on the laptop, logged in as Cutu's number (the allowlisted number). Open the chat with the business number.
3. Place the phone mirror on the left half and WhatsApp Web on the right half.
4. Close every other window. Turn on Do Not Disturb (Windows Focus). Hide the taskbar if you can.
5. Start the recording with **Snipping Tool → Record** (select the full screen, sound on) or **Win + Alt + R** (Xbox Game Bar).
6. Use the laptop mic for the voices. Keep the room quiet; turn off fans and TV.

**Setup B: phone screen-record**
1. On Cutie's phone, start the built-in screen recorder with microphone audio on.
2. For the WhatsApp beats, film Cutu's phone with the second phone, or record Cutu's phone screen too and use those clips for takes 2 to 4.

**Both setups, on the phones**
- Do Not Disturb on. Brightness full. Volume 70%. Battery saver off. Phones on charge.
- Cutie's phone: open the PWA from the home-screen icon. The Counter tab shows "Button dabakar boliye".

## 2. Order of work

1. Reset the demo shop:
   ```powershell
   uv run python scripts/demo_reset.py --yes
   ```
   Expect: 8 customers, Ramesh Sharma ₹1,250, chain OK. The reset keeps the WhatsApp window.
2. **Send "Hi" from Cutu's phone to the business number**, 10 minutes before filming. Buttons and the voice note need WhatsApp's 24-hour window; this message refreshes it.
3. **Rehearse the whole flow once without recording** (the screenshot step has not run live yet). Do takes 1 to 4 below. Open `/dashboard.html` on Cutie's laptop or phone (same shop token as the counter app). You need the **Payment check** card, **Accept**, and "Gupta ji ne … confirm kar diya" on Cutu's phone. Then reset again (step 1). Cost: 7 WhatsApp sends and one full payment (the Pay button asks the whole payable amount).
4. Start recording. Clap once. **Take 1:** Cutie: "Ramesh Sharma ji, do sau ka atta udhaar." Cutu: "Haan, do sau sahi hai." Show the receipt. Stop.
5. Start recording. **Take 2:** Cutu taps **Galat hai** on that receipt, plays about 6 s of the voice note, taps **Haan, sahi hai**, shows the message with **₹1,450 Pay karein**. Stop.
6. Start recording. **Take 3:** Cutu taps **₹1,450 Pay karein**; the UPI app shows the shop's UPI id and ₹1,450. Stop before the UPI PIN screen. Enter the PIN off camera and finish the payment. **Take the success screenshot.**
7. Start recording. **Take 4:** the request "Payment ho gaya ho to UPI app ka screenshot yahan bhejein." is already in the chat (1 s after the tap). Cutu sends the screenshot **as a photo** (gallery/camera icon, not "Document") and shows "Gupta ji payment check karke aapko confirm karenge". Cutie taps **Accept** on the dashboard card. Cutu shows "Gupta ji ne ₹1,450 ka payment confirm kar diya… khata ab ₹0 hai". Stop.
8. Watch all takes once. Check section 4.
9. If a take fails, go back to step 1. Takes 1 to 4 must come from one run (the receipts belong to one entry).

**Retake rules**
- A turn takes longer than 4 s (Gemini sometimes spikes): retake.
- The app asks a clarifying question instead of the read-back (unclear audio): speak closer and retake.
- A notification, a personal message, the UPI PIN, a bank balance or a phone number other than the demo ones is on screen: retake.
- The receipt arrives without buttons (the window was closed): reset, send "Hi" and retake.
- Tap the buttons on the **newest** messages only. Buttons from before a reset are ignored on purpose.
- The dashboard card says "Dekhiye: …" instead of "✓ checks theek": a check failed (for example a reused screenshot, or one from before the Pay tap). You can still Accept after checking your bank app, or reset and redo.

**WhatsApp sends per full run:** 7 (receipt, voice note, question, Pay message, screenshot request, "check karke confirm karenge", "confirm kar diya"), all to the allowlisted number. Rehearsal + one filmed run = 14.

**Optional extra (not in the 2-minute cut):** send a second, mismatched screenshot. The dashboard shows "Dekhiye: amount (…)"; **Reject** sends "Ramesh Sharma ji, Gupta ji ko ye payment abhi account mein nahi dikha…". Or tap **Gupta ji se baat** instead of Haan: the PWA shows an **Aapatti** card; **Entry galat thi** adds a REVERSAL entry and sends an apology.

## 3. Assemble (one command)

1. Copy the takes to `video/raw/` as `take1.mp4` … `take4.mp4` (any extension works: mp4, mov, mkv).
2. Run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File video/assemble.ps1
   ```
3. If a take has dead time at the start (the clap, setup), trim it, for example:
   ```powershell
   powershell -ExecutionPolicy Bypass -File video/assemble.ps1 -Take1Start 3.2 -Take2Start 1.5 -Take3Start 0.5 -Take4Start 2.0
   ```
4. Output: `video/out/bolkhata_demo.mp4` (1920x1080, 30 fps, audio normalised to -14 LUFS, English subtitles, at most 2:00).

Options: `-Take1Len` … `-Take4Len` change the used length (then move the cues in `subs.srt`), `-NoSubs` skips the
subtitles, `-Placeholder` builds a test cut with green slates in place of missing takes.

## 4. Before upload

- [ ] Watch the whole video with sound, once on the laptop and once on a phone.
- [ ] Every subtitle matches what is said and shown.
- [ ] No personal data on screen: no other chats, no email, no phone number except what the demo shows.
- [ ] Length is at most 2:00 (the script prints it).
- [ ] Upload to YouTube as Unlisted or Public (as the rules say). Open the link in a private window: it plays without sign-in.
- [ ] Paste the link into `docs/SUBMISSION.md` and the Hack2skill form.

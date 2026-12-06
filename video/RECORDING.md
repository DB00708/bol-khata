# Recording guide: the two real takes

You record 2 takes. Everything else is built. Total hands-on time: about 30 minutes.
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
2. For the WhatsApp beats, film Cutu's phone with the second phone, or record Cutu's phone screen too and use it as take 2.

**Both setups, on the phones**
- Do Not Disturb on. Brightness full. Volume 70%. Battery saver off. Phones on charge.
- Cutie's phone: open the PWA from the home-screen icon. The Counter tab shows "Button dabakar boliye".

## 2. Order of work

1. Reset the demo shop:
   ```powershell
   uv run python scripts/demo_reset.py --yes
   ```
   Expect: 8 customers, Ramesh Sharma ₹1,250, chain OK.
2. **Send any WhatsApp message from Cutu's phone to the business number** (for example "Hi"). Do it after the reset and 10 minutes before filming. The receipt buttons and the voice note need WhatsApp's 24-hour window; this message opens it. (The reset keeps a window that is already open, but a fresh "Hi" makes sure.)
3. Rehearse once without recording: Cutie says "Ramesh Sharma ji ka kitna baaki hai?" Expect "₹1,250 baaki". This does not write anything.
4. Start the recording. Clap once (it marks the start). Record **take 1** (see `SCRIPT.md`). Stop.
5. Start the recording again. Record **take 2** straight away. No reset between take 1 and take 2: take 2 disputes take 1's entry with the **Galat hai** button.
6. Watch both takes once. Check the list in section 4.
7. If a take fails, go back to step 1 (reset, send "Hi" again, then take 1 and take 2).

**Retake rules**
- A turn takes longer than 4 s (Gemini sometimes spikes): retake.
- The app asks a clarifying question instead of the read-back (unclear audio): speak closer and retake.
- A notification, a personal message, an email or a phone number other than the demo ones is on screen: retake.
- The receipt arrives without buttons (the window was closed): the app sent the approved template. Either type **NAHI** under it (same result: disputed + voice note), or reset, send "Hi" and retake.

**WhatsApp sends per full attempt:** 3 (1 receipt + 1 voice note + 1 text), all to the allowlisted number.

**Optional extra (not in the 2-minute cut):** tap **Sahi hai** instead of Galat hai. Cutu gets "Dhanyavaad … Kul baaki ₹1,450" with a **₹1,450 Pay karein** button, then a **Maine pay kar diya** button. Tapping it shows the owner a card on the Counter tab: "Ramesh Sharma kehte hain ₹1,450 UPI se de diya. Confirm karein?" **Haan** writes the payment (balance ₹0, receipt "₹1,450 mil gaye…"); **Nahi** changes nothing. 3 more sends. Reset before filming the main takes.

## 3. Assemble (one command)

1. Copy the takes to `video/raw/` as `take1.mp4` and `take2.mp4` (any extension works: mp4, mov, mkv).
2. Run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File video/assemble.ps1
   ```
3. If a take has dead time at the start (the clap, setup), trim it, for example:
   ```powershell
   powershell -ExecutionPolicy Bypass -File video/assemble.ps1 -Take1Start 3.2 -Take2Start 1.5
   ```
4. Output: `video/out/bolkhata_demo.mp4` (1920x1080, 30 fps, audio normalised to -14 LUFS, English subtitles, at most 2:00).

Options: `-Take1Len` / `-Take2Len` change the used length (then move the cues in `subs.srt`), `-NoSubs` skips the
subtitles, `-Placeholder` builds a test cut with green slates in place of missing takes.

## 4. Before upload

- [ ] Watch the whole video with sound, once on the laptop and once on a phone.
- [ ] Every subtitle matches what is said and shown.
- [ ] No personal data on screen: no other chats, no email, no phone number except what the demo shows.
- [ ] Length is at most 2:00 (the script prints it).
- [ ] Upload to YouTube as Unlisted or Public (as the rules say). Open the link in a private window: it plays without sign-in.
- [ ] Paste the link into `docs/SUBMISSION.md` and the Hack2skill form.

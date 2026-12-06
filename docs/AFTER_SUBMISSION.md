# After submission: revert list

Do these after the form is submitted and the video link is checked. Each step is one command or one console action.
Order: stop the spend first, then the sends, then the clean-up.

Wait until judging ends before steps 1 and 4 if judges may open the live URL (min-instances 0 only adds a ~6 s cold start).

| # | What | Why | Who |
| --- | --- | --- | --- |
| 1 | Cloud Run min-instances 0 | stops the always-on instance cost | Claude or you |
| 2 | WhatsApp sends off | no message can leave by accident | Claude or you |
| 3 | Pause the outbox sweep scheduler | stops the 5-minute pings | Claude or you |
| 4 | Purge the `reminders` queue (approved) | the demo reminders (from smoke runs and takes) are due from 12 Dec | Claude or you |
| 5 | Revoke the demo shop token | the token was pasted into the demo phone | Claude or you |
| 6 | Cancel the Gemini Enterprise trial **before 3 Jan 2027** | the trial turns paid | **you** (console login) |
| 7 | WhatsApp webhook subscription: keep or delete | there is no override; the app-level subscription is the only one | Claude or you |
| 8 | Switch ADC back to your other project | ADC points at bolkhata-demo | **you** (browser login) |
| 9 | Optional: rotate `wa-token` and change the WhatsApp two-step PIN | the token and PIN were used during the build | **you** (Business Manager) |

## Commands (PowerShell, from the repo root)

1. Min-instances 0:
   ```powershell
   gcloud --configuration=bolkhata run services update bolkhata-api --region asia-south1 --min-instances 0
   ```
2. Sends off (the allowlist stays):
   ```powershell
   gcloud --configuration=bolkhata run services update bolkhata-api --region asia-south1 --update-env-vars WA_SEND_ENABLED=false
   ```
3. Pause the scheduler:
   ```powershell
   gcloud --configuration=bolkhata scheduler jobs pause outbox-sweep --location asia-south1
   ```
4. Purge the reminders queue (cannot be undone; every task in it is a demo reminder):
   ```powershell
   gcloud --configuration=bolkhata tasks queues purge reminders --location asia-south1
   ```
5. Revoke the demo shop token: disable the secret version and delete its hash from Firestore.
   ```powershell
   gcloud --configuration=bolkhata secrets versions disable latest --secret shop-token-shop_gupta
   ```
   ```powershell
   uv run python -c "from google.cloud import firestore; db=firestore.Client(project='bolkhata-demo'); [d.reference.delete() for d in db.collection('shop_tokens').where('shop_id','==','shop_gupta').stream()]"
   ```
   The throwaway tokens of `live_smoke.py` and `cloud_smoke.py` were in memory only and are already revoked.
6. Gemini Enterprise trial: open the Gemini Enterprise page in the Cloud console for project `bolkhata-demo`, go to the subscription, and cancel it before 3 Jan 2027. Optionally delete the app `bol-khata_1796383486277` and the Agent Runtime engine `8149237137447845888` (Agent Runtime already runs with min 0).
7. WhatsApp webhook. There is no per-WABA override. To keep receiving statuses, do nothing. To remove the app-level subscription, call (Graph API, app access token, no Facebook login needed):
   `DELETE https://graph.facebook.com/v25.0/<APP_ID>/subscriptions?object=whatsapp_business_account`
8. ADC:
   ```powershell
   gcloud auth application-default login
   ```
   ```powershell
   gcloud auth application-default set-quota-project <your other project>
   ```
   Then delete the "Google Cloud ADC (temporary)" section in `~/.claude/CLAUDE.md`.
9. Business Manager → System users → `bolkhata-api` → revoke and regenerate the token; add the new value as a new version of the `wa-token` secret. Change the two-step PIN of the business number. Both need a Meta login, so wait until your Facebook account is unlocked.

## Also

- Button templates `udhaar_receipt_btn_hi` and `udhaar_reminder_btn_hi` were submitted on 6 Dec and are not used by the code. Keep them for later, or delete them (Graph API `DELETE /<WABA_ID>/message_templates?name=<name>`).

## Not needed

- `WA_ASSUME_WINDOW` is already false (revision 00015 onward).
- The private clip bucket keeps public access prevention; keep it, or delete `gs://bolkhata-demo-clips` once judging ends.

My nani's chemist asked her for ₹12,000. She owed ₹9,500.

For about two and a half years, my grandmother bought medicines on a monthly khata from the same neighbourhood chemist. She kept no record. His book was the only one.

Her bill was usually ₹8,000 to ₹9,000, sometimes ₹10,000. Then one month he asked for ₹12,000.

She disagreed. Neither had proof, only her memory against his handwritten book.

They spent an hour to an hour and a half matching every item against her old prescriptions. They agreed on ₹9,500. She paid ₹10,000, and he apologized.

Nobody cheated on purpose. The money was sorted out, but the relationship never recovered. From then on, she kept her own notebook of every purchase.

An honest mistake and a dishonest one look the same when nobody has proof. This happens in kirana shops, chemists and dairies across India, often with elderly customers who can't easily check a written ledger.

So I built the thing that would have saved those 90 minutes. Bol Khata is a voice-first udhaar ledger on WhatsApp.

1. The shopkeeper speaks the entry in Hindi or Hinglish: "Sharma ji, do kilo cheeni, 90 rupaye."
2. The customer confirms it on WhatsApp in their own voice. Both sides get a receipt. Only confirmed entries go into the bill.
3. If the customer says "galat hai", Bol Khata plays back both original voice clips. The dispute takes seconds. If they still disagree, the shopkeeper reviews it and adds a correction as a new entry. Nothing is erased.
4. Reminders carry a UPI pay link. Payment screenshots are checked automatically against the amount and payee, and the shopkeeper confirms each one.

My nani would have had proof of every purchase without writing anything down.

Under the hood, Gemini on Google Cloud's Vertex AI proposes each entry from the voice note. It can only suggest. Plain code decides what gets saved. The append-only ledger runs on Cloud Run, Firestore and the WhatsApp Business API, built with Google's Agent Development Kit and registered as an agent in Gemini Enterprise.

On voice notes we recorded ourselves, it understood 86% of shopkeeper entries correctly, saved 0 wrong entries, and costs about ₹0.08 per entry.

My partner and I recorded the demo voice notes ourselves: she played the shopkeeper, I played the customer. When I replied "galat hai", one voice note came back with both our clips. That is the proof my nani never had.

Has a khata dispute ever happened in your family?

Thank you @Google Cloud, @YourStory and @Hack2skill for the Build with Google Gemini hackathon.
Demo: [VIDEO_LINK]
Code: https://github.com/DB00708/bol-khata

#BuildWithGemini #GoogleCloud #Gemini #VertexAI #BuildInPublic

---
Before posting:
- Type "@" and pick Google Cloud, YourStory and Hack2skill from the dropdown. Pasted text does not tag.
- Replace [VIDEO_LINK].
- After it is live, copy the post's own link into Hack2skill's Google Form ("Share your post link" in their 4 Dec email). Today.

"""Draw docs/impact_card.png, the end card for the video (needs matplotlib):  python docs/make_impact_card.py
Every number here is measured: real-set eval 2026-12-06_0043 (eval/results), synthetic eval of 5 Dec."""
import json
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

BRAND, INK, MUTED = "#1f3a2e", "#1d1d1b", "#6b6a64"
fig, ax = plt.subplots(figsize=(16, 9), dpi=150)
ax.set_xlim(0, 160); ax.set_ylim(0, 90); ax.axis("off")
fig.patch.set_facecolor("#f6f3ec")

ax.text(80, 82, "Bol Khata", ha="center", fontsize=40, weight="bold", color=BRAND)
ax.text(80, 74, "Speak the entry. The customer confirms in their own voice. Code commits.", ha="center",
        fontsize=17, color=INK)

tiles = [("0", "wrong commits", "32 real + 673 synthetic confirms:\nevery nahi, unclear, wrong amount,\nreplayed clip blocked"),
         ("1.27 s", "server time per turn (p50)", "p95 1.75 s; real voices;\nconfirm p50 1.30 s"),
         ("₹0.08", "model cost per entry", "₹99 a month for a shop\nwith 1,200 entries (₹92.97/$)"),
         ("86%", "entry accuracy, real voices", "31 of 36 owner lines, holdout 9/9;\nevery entry is read back first")]
for i, (big, label, sub) in enumerate(tiles):
    x = 6 + i * 38
    ax.add_patch(FancyBboxPatch((x, 30), 34, 34, boxstyle="round,pad=0.4,rounding_size=2", fc="white", ec="#e3ded2", lw=1.5))
    ax.text(x + 17, 53, big, ha="center", fontsize=40, weight="bold", color=BRAND)
    ax.text(x + 17, 43.5, label, ha="center", fontsize=13, weight="bold", color=INK)
    ax.text(x + 17, 39.5, sub, ha="center", va="top", fontsize=11, color=MUTED, linespacing=1.4)

foot = "Measured 6 Dec 2026 on 82 real voice clips (quiet, TV noise, roles swapped). 201 tests pass."
h2 = Path(__file__).resolve().parent / "holdout2_result.json"   # written by scripts/holdout2_pipeline.py, if a fresh holdout was recorded
if h2.exists():
    r = json.loads(h2.read_text(encoding="utf-8"))
    foot += f" Fresh holdout: {r['owner_right']}/{r['owner_n']} entries, {r['wrong_commits']} wrong commits."
ax.text(80, 21, foot, ha="center", fontsize=15, color=INK)
ax.text(80, 15, "Disputes end with the customer's own clip. Reminders carry a one-tap UPI link.", ha="center", fontsize=15, color=INK)
ax.text(80, 6, "ADK agent on Gemini · Agent Runtime · Gemini Enterprise · Cloud Run · Firestore · WhatsApp Cloud API",
        ha="center", fontsize=11.5, color=MUTED)
out = Path(__file__).with_name("impact_card.png")
fig.savefig(out, bbox_inches="tight", facecolor=fig.get_facecolor())
print(out)

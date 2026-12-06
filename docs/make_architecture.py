"""Draw docs/architecture.png (needs matplotlib):  python docs/make_architecture.py"""
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

INK, MUTED, BRAND, MODEL, CODE, STORE, EXT = "#1d1d1b", "#6b6a64", "#1f3a2e", "#e8f0fe", "#e6f4ea", "#fef7e0", "#f3e8fd"

fig, ax = plt.subplots(figsize=(16, 9), dpi=150)
ax.set_xlim(0, 160)
ax.set_ylim(0, 90)
ax.axis("off")


def box(x, y, w, h, title, lines=(), fill="#ffffff", edge=INK):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.4,rounding_size=1.6",
                                fc=fill, ec=edge, lw=1.4))
    ax.text(x + w / 2, y + h - 2.6, title, ha="center", va="top", fontsize=11.5, weight="bold", color=INK)
    for i, ln in enumerate(lines):
        ax.text(x + w / 2, y + h - 6.6 - i * 3.3, ln, ha="center", va="top", fontsize=9, color=INK)


def arrow(x1, y1, x2, y2, label="", color=INK, dy=1.4, style="-|>", ls="-", dx=0.0, ha="center"):
    ax.add_patch(FancyArrowPatch((x1, y1), (x2, y2), arrowstyle=style, mutation_scale=14, lw=1.4,
                                 color=color, linestyle=ls))
    if label:
        ax.text((x1 + x2) / 2 + dx, (y1 + y2) / 2 + dy, label, ha=ha, va="bottom", fontsize=8.5, color=MUTED)


ax.text(80, 87, "Bol Khata: the model proposes, code commits, the customer's voice is the proof",
        ha="center", va="top", fontsize=16, weight="bold", color=BRAND)

# Phone
box(2, 46, 22, 26, "Phone PWA", ["Owner holds the button:", "\"Ramesh Sharma ji,", "do sau ka atta udhaar\"",
                                   "Customer: \"Haan, do sau\"", "read-back text + voice", "latency + ₹ overlay"])

# Cloud Run frame
ax.add_patch(FancyBboxPatch((30, 18), 96, 60, boxstyle="round,pad=0.4,rounding_size=2", fc="#fafaf7",
                            ec=MUTED, lw=1.2, linestyle="--"))
ax.text(32, 76.5, "Cloud Run  bolkhata-api  (FastAPI, asia-south1)", fontsize=10.5, color=MUTED, va="top")

box(34, 50, 26, 22, "Owner turn", ["ADK agent, 7 typed tools", "Gemini 3.5 Flash-Lite", "audio in, LOW thinking",
                                   "hedged duplicate call", "→ proposal only"], fill=MODEL)
box(64, 50, 26, 22, "Policy guard (code)", ["customer must exist", "name words re-matched", "Hindi number words",
                                            "re-parsed, cap ₹10,000", "else: ask, never guess"], fill=CODE)
box(94, 50, 28, 22, "Verifier", ["customer clip → Gemini", "YES / NO + heard ₹", "SHA-256 of clip on upload",
                                 "commit only if YES and", "heard ₹ = proposed ₹"], fill=MODEL)
box(64, 22, 28, 22, "Ledger commit (code)", ["one Firestore transaction", "append-only hash chain", "clip used once only",
                                             "balance + outbox row", "verify_chain.py"], fill=CODE)
box(96, 22, 26, 22, "Notifier", ["outbox worker, idempotent", "receipt, reminder,", "proof voice note",
                                 "recipient allowlist", "\"NAHI\" → DISPUTED"], fill=CODE)
box(34, 22, 26, 22, "Stores", ["Firestore: shops,", "entries, proposals", "GCS (private): clips", "by SHA-256",
                               "Secret Manager: tokens"], fill=STORE)

arrow(24, 62, 34, 62, "owner clip")
arrow(60, 61, 64, 61)
arrow(24, 47.2, 100, 49.4, "customer clip", dy=-3.6)
arrow(77, 50, 77, 44, "proposal", dx=1.2, dy=-2.4, ha="left")
arrow(108, 50, 85, 44, "verdict", dx=4.5, dy=-2.6, ha="left")
arrow(92, 33, 96, 33)
arrow(64, 33, 60, 33, style="<|-|>")

# External
box(132, 50, 26, 22, "WhatsApp Cloud API", ["receipt with hash", "reminder + /pay link", "→ UPI app, amount filled",
                                             "/proof page + clip", "customer replies"], fill=EXT)
box(132, 22, 26, 22, "Cloud Tasks +", ["Cloud Scheduler", "reminder on due date", "outbox sweep every 5 min",
                                       "OIDC-signed calls"], fill=EXT)
arrow(122, 36, 132, 56)
ax.text(130.5, 41, "send", fontsize=8.5, color=MUTED, ha="center")
arrow(132, 66, 122, 40)
ax.text(124.5, 46, "webhook (HMAC)", fontsize=8.5, color=MUTED, ha="center", rotation=68)
arrow(132, 33, 122, 31, "OIDC")

# Gemini Enterprise
box(2, 2, 46, 14, "Gemini Enterprise app", ["\"Ramesh Sharma ji ka kitna baaki hai?\"", "user email passed to the agent"], fill=EXT)
box(56, 2, 52, 14, "ADK agent on Agent Runtime", ["get_balance · send_proof · send_reminder · daily_summary",
                                                  "Google ID token + user email → ge_users → shop"], fill=MODEL)
arrow(48, 9, 56, 9)
arrow(82, 16.4, 82, 21.4)
ax.text(83.5, 18.3, "API calls", fontsize=8.5, color=MUTED, va="center")

ax.text(80, 82.5, "blue = Gemini    green = deterministic code    yellow = storage    purple = external",
        ha="center", fontsize=9.5, color=MUTED)

out = Path(__file__).with_name("architecture.png")
fig.savefig(out, bbox_inches="tight", facecolor="white")
print(out)

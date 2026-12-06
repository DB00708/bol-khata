"""Draw evidence/ge_card.png (1920x1080): the Gemini Enterprise registration + two Agent Runtime answers.

Every line comes from evidence/ge_registration.txt and evidence/agent_runtime_queries.txt (real API reads).
Run: py -3.12 docs/make_ge_card.py
"""
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

ROOT = Path(__file__).resolve().parents[1]
BRAND, INK, MUTED, BG, BLUE, GREEN = "#1f3a2e", "#1d1d1b", "#6b6a64", "#f6f3ec", "#e8effc", "#e6f3e8"
reg = dict(ln.split(" : ", 1) for ln in (ROOT / "evidence/ge_registration.txt").read_text(encoding="utf-8").splitlines()
           if " : " in ln)
reg = {k.strip(): v.strip() for k, v in reg.items()}
qa = []
for ln in (ROOT / "evidence/agent_runtime_queries.txt").read_text(encoding="utf-8").splitlines():
    if " -> " in ln and " | " in ln:
        q, rest = ln.split(" -> ", 1)
        tool = rest.split("'")[1] if "'" in rest else ""
        qa.append((q.strip(), tool, rest.rsplit(" | ", 1)[1].strip()))

fig = plt.figure(figsize=(12.8, 7.2), dpi=150)
ax = fig.add_axes([0, 0, 1, 1])
ax.set_xlim(0, 160); ax.set_ylim(0, 90); ax.axis("off")
fig.patch.set_facecolor(BG)
ax.text(80, 82, "The same ledger, as an agent in Gemini Enterprise", ha="center", fontsize=24, weight="bold", color=BRAND)
ax.text(80, 76.5, "ADK agent on Agent Runtime, registered in a Gemini Enterprise app", ha="center", fontsize=14, color=MUTED)


def card(x, y, w, h, fc):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.4,rounding_size=2", fc=fc, ec="#d9d4c7", lw=1.4))


card(6, 14, 64, 56, "white")
ax.text(10, 65, "Gemini Enterprise registration", fontsize=15, weight="bold", color=INK)
rows = [("Agent", reg.get("display name", "")), ("State", reg.get("state", "")),
        ("Agent id", reg.get("agent id", "")), ("App", reg.get("app (engine)", "").split()[0]),
        ("Runtime", "Agent Runtime, asia-south1"), ("Engine", reg.get("runtime", "").rsplit("/", 1)[-1]),
        ("Published", reg.get("published", "").split()[0])]
for i, (k, v) in enumerate(rows):
    y = 58 - i * 5.8
    ax.text(10, y, k, fontsize=12.5, color=MUTED)
    col = "#1e7d32" if v == "ENABLED" else INK
    ax.text(27, y, v, fontsize=12.5, color=col, weight="bold" if v == "ENABLED" else "normal", family="monospace")
ax.text(10, 17, "Read via the Discovery Engine REST API", fontsize=10.5, color=MUTED, style="italic")

card(76, 14, 78, 56, "white")
ax.text(80, 65, "Agent Runtime: live answers", fontsize=15, weight="bold", color=INK)
for i, (q, tool, a) in enumerate(qa[:2]):
    y0 = 54 - i * 20
    card(80, y0, 70, 6, BLUE)
    ax.text(82, y0 + 3, f"Owner:  {q}", fontsize=12.5, va="center", color=INK)
    ax.text(82, y0 - 3.2, f"tool: {tool}", fontsize=10.5, color=MUTED, family="monospace")
    card(82, y0 - 11, 68, 6, GREEN)
    ax.text(84, y0 - 8, f"Agent:  {a}", fontsize=12, va="center", color=INK, weight="bold")
ax.text(80, 17, "Balances come from the ledger API, never from the model", fontsize=10.5,
        color=MUTED, style="italic")
ax.text(80, 6, "Gemini Enterprise · Agent Runtime · ADK · Cloud Run · Firestore", ha="center", fontsize=12, color=MUTED)
out = ROOT / "evidence" / "ge_card.png"
fig.savefig(out, facecolor=BG)
print(out)

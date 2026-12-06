// Owner dashboard: the whole ledger, what each customer owes, payments with their screenshots, and the
// "verify" queue. Same shop token as the counter app (localStorage "bk_token"). Polls at PWA_POLL_MS.
"use strict";
const $ = (id) => document.getElementById(id);
let token = localStorage.getItem("bk_token") || "";
let selected = null;
let pollMs = 5000;
let timer = null;
let demo = false;                 // read-only view without a token (server: DEMO_PUBLIC_SHOP)
const imgCache = {};

const RS = (p) => "₹" + (Math.round((p || 0)) / 100).toLocaleString("en-IN", { maximumFractionDigits: 2 });
const WHEN = (iso) => iso ? new Date(iso).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "–";
const RECEIPT = {
  PENDING: ["jawab baaki", "warn"], ACKNOWLEDGED: ["sahi maana", "ok"], DISPUTED: ["galat bola", "bad"],
  ESCALATED: ["aapse baat chahiye", "bad"], RESOLVED_BY_CUSTOMER: ["sahi maana (sunke)", "ok"],
  RESOLVED_BY_OWNER: ["baat ke baad sahi", "ok"], REVERSED: ["hata di", "bad"],
};
const SOURCE = { voice: "voice + customer ki haan", screenshot_verified: "screenshot (auto)", owner_accepted: "screenshot, aapne verify kiya" };
const CLAIM = {
  REVIEW: ["verify karna hai", "warn"], ACCEPTED: ["aapne accept kiya", "ok"], REJECTED: ["aapne reject kiya", "bad"],
  AUTO_ACCEPTED: ["auto", "blue"], KEPT: ["auto, aapne rakha", "ok"], UNDONE: ["undo kiya", "bad"],
};
const CHECK = { payee: "UPI id / naam", amount: "amount", status: "status", time: "time", txn_id: "UTR",
  txn_id_reused: "UTR pehle use hua", image_reused: "image pehle aayi", unreadable: "padha nahi gaya",
  no_link: "Pay link nahi", nothing_due: "kuch baaki nahi" };

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) { if (k === "class") e.className = v; else if (k.startsWith("on")) e[k] = v; else e.setAttribute(k, v); }
  for (const k of kids) e.append(k instanceof Node ? k : document.createTextNode(k ?? ""));
  return e;
}
const pill = ([t, c]) => el("span", { class: "pill " + (c || "") }, t);

async function api(path, opts = {}) {
  const headers = Object.assign(token ? { Authorization: `Bearer ${token}` } : {}, opts.headers || {});
  const res = await fetch(path, Object.assign({}, opts, { headers }));
  if (res.status === 401) { showSetup(token ? "Token galat hai." : ""); throw new Error("unauthorized"); }
  return res;
}

async function shot(id, img) {
  if (!imgCache[id]) {
    const r = await api(`/v1/payments/${encodeURIComponent(id)}/image`);
    if (!r.ok) return;
    imgCache[id] = URL.createObjectURL(await r.blob());
  }
  img.src = imgCache[id];
}
function openShot(id) { shot(id, $("shot-img")).then(() => $("shot").showModal()); }

function facts(f, expected) {
  f = f || {};
  const seen = typeof f.amount_inr === "number" ? "₹" + f.amount_inr.toLocaleString("en-IN") : "?";
  return el("div", { class: "facts" },
    el("div", {}, el("b", {}, "Screenshot: "), `${seen}` + (expected ? ` (maanga ${RS(expected)})` : "")),
    el("div", {}, el("b", {}, "To: "), f.payee_vpa || f.payee_name || "?"),
    el("div", {}, el("b", {}, "UTR: "), f.utr_or_txn_id || "?", "  ·  ", f.status || "?"),
    el("div", {}, el("b", {}, "Time: "), f.datetime || "?", f.app ? `  ·  ${f.app}` : ""));
}
function hints(failed) {
  if (!failed || !failed.length) return el("span", { class: "hint ok" }, "✓ checks theek: UPI id, amount, time, naya UTR");
  return el("span", { class: "hint bad" }, "Dekhiye: " + failed.map((x) => CHECK[x] || x).join(", "));
}

async function decide(id, yes, buttons) {
  buttons.forEach((b) => (b.disabled = true));
  try {
    const r = await api(`/v1/payments/${encodeURIComponent(id)}/decision`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ op_id: crypto.randomUUID(), yes }) });
    if (!r.ok) throw new Error(String(r.status));
  } catch (e) { buttons.forEach((b) => (b.disabled = false)); alert("Nahi ho paya, dobara try karein."); return; }
  await refresh();
}

function verifyCard(p) {
  const img = el("img", { class: "thumb", alt: "screenshot", title: "Bada dekhein" });
  if (p.has_image) { shot(p.id, img); img.onclick = () => openShot(p.id); } else img.hidden = true;
  const auto = p.state === "AUTO_ACCEPTED";
  const a = el("button", { class: "btn primary" }, auto ? "Theek hai" : "Accept");
  const b = el("button", { class: "btn danger" }, auto ? "Undo" : "Reject");
  a.onclick = () => decide(p.id, true, [a, b]);
  b.onclick = () => decide(p.id, false, [a, b]);
  return el("div", { class: "card " + (auto ? "done" : "review") }, img,
    el("div", { class: "body" },
      el("div", { class: "title" }, `${p.customer_name || p.customer_id} ji`, " ", pill(CLAIM[p.state] || [p.state])),
      el("div", { class: "muted small" }, WHEN(p.created_at)),
      facts(p.fields, p.expected_paise), hints(p.checks_failed),
      demo ? el("div", { class: "muted small" }, "Demo view: only the shopkeeper can Accept or Reject.") : el("div", { class: "actions" }, a, b)));
}

function claimCard(c) {
  const img = el("img", { class: "thumb", alt: "screenshot" });
  if (c.has_image) { shot(c.id, img); img.onclick = () => openShot(c.id); } else img.hidden = true;
  const decided = c.decided_at ? `${c.decided_by === "owner" ? "Aapne" : "System ne"} ${WHEN(c.decided_at)} ko` : "";
  return el("div", { class: "card" + (c.state === "REVIEW" ? " review" : "") }, img,
    el("div", { class: "body" },
      el("div", { class: "title" }, c.amount_paise ? RS(c.amount_paise) : "Screenshot", " ", pill(CLAIM[c.state] || [c.state])),
      el("div", { class: "muted small" }, `Aaya ${WHEN(c.created_at)}`, decided ? ` · ${decided}` : "", c.entry_seq ? ` · entry #${c.entry_seq}` : ""),
      facts(c.fields, c.expected_paise), hints(c.checks_failed)));
}

async function loadTimeline(cid) {
  const r = await api(`/v1/customers/${encodeURIComponent(cid)}/timeline`);
  if (!r.ok) return;
  const t = await r.json();
  $("detail").hidden = false;
  $("d-name").textContent = `${t.name} ji`;
  $("d-tiles").replaceChildren(...[["Kul baaki", t.balance_paise], ["Payable", t.payable_paise], ["Vivaad", t.disputed_paise], ["Jawab baaki", t.pending_paise]]
    .map(([k, v]) => el("div", { class: "tile" }, el("div", { class: "k" }, k), el("div", { class: "v" }, RS(v)))));
  const rows = t.entries.map((e) => {
    const rc = e.receipt_state ? pill(RECEIPT[e.receipt_state] || [e.receipt_state]) : "";
    const how = e.type === "REVERSAL" ? `entry #${e.reverses_seq} hatayi` : (SOURCE[e.source] || e.source || "");
    const view = e.claim_id ? el("button", { class: "btn", onclick: () => openShot(e.claim_id) }, "Screenshot") : "";
    const sign = e.type === "CREDIT" ? "+" : "−";
    return el("tr", { class: e.receipt_state === "REVERSED" ? "rev" : "" },
      el("td", {}, String(e.seq)), el("td", {}, WHEN(e.committed_at)),
      el("td", {}, e.type === "CREDIT" ? "Udhaar" : e.type === "PAYMENT" ? "Payment" : "Hataya"),
      el("td", {}, e.item || ""), el("td", { class: "r" }, sign + RS(e.amount_paise)),
      el("td", {}, how), el("td", {}, rc), el("td", {}, view));
  });
  $("d-entries").tBodies[0].replaceChildren(...(rows.length ? rows : [el("tr", {}, el("td", { colspan: "8", class: "empty" }, "Koi entry nahi."))]));
  $("d-claims").replaceChildren(...(t.claims.length ? t.claims.map(claimCard) : [el("div", { class: "empty" }, "Abhi koi screenshot nahi.")]));
}

async function refresh() {
  try {
    const [dr, pr] = await Promise.all([api("/v1/dashboard"), api("/v1/payments")]);
    if (!dr.ok || !pr.ok) return;
    const d = await dr.json(), pays = await pr.json();
    $("t-total").textContent = RS(d.total_paise);
    $("t-payable").textContent = RS(d.payable_paise);
    $("t-verify").textContent = String(d.to_verify);
    const review = pays.filter((p) => p.state === "REVIEW").concat(pays.filter((p) => p.state === "AUTO_ACCEPTED"));
    $("verify").replaceChildren(...(review.length ? review.map(verifyCard) : [el("div", { class: "empty" }, "Sab verify ho gaye. ✓")]));
    $("customers").tBodies[0].replaceChildren(...d.customers.map((c) => {
      const tr = el("tr", { class: c.id === selected ? "sel" : "" },
        el("td", {}, c.name), el("td", { class: "r" }, RS(c.balance_paise)), el("td", { class: "r" }, RS(c.payable_paise ?? c.balance_paise)),
        el("td", { class: "r" }, RS(c.disputed_paise)), el("td", { class: "r" }, RS(c.pending_paise)),
        el("td", { class: "r" }, RS(c.paid_paise)), el("td", {}, WHEN(c.last_payment_at)));
      tr.onclick = () => { selected = c.id; refresh(); };
      return tr;
    }));
    if (!selected && d.customers.length) selected = d.customers.find((c) => c.balance_paise || c.paid_paise || c.pending_paise || c.disputed_paise)?.id || d.customers[0].id;
    if (selected) await loadTimeline(selected);
    $("updated").textContent = "updated " + new Date().toLocaleTimeString("en-IN");
  } catch (e) { if (e.message !== "unauthorized") $("updated").textContent = "network issue, retrying"; }
}

function showSetup(msg) { $("setup").hidden = false; $("main").hidden = true; $("setup-msg").textContent = msg || ""; if (timer) clearInterval(timer); }
$("save-token").onclick = async () => {
  const t = $("token").value.trim(); $("token").value = "";
  if (!t) return;
  const r = await fetch("/v1/config", { headers: { Authorization: `Bearer ${t}` } });
  if (!r.ok) return showSetup("Token galat hai.");
  token = t; localStorage.setItem("bk_token", token);
  start();
};

async function start() {
  $("setup").hidden = true; $("main").hidden = false;
  try {
    const c = await (await api("/v1/config")).json();
    pollMs = Math.max(500, c.pwa_poll_ms || 5000);
    demo = !!c.demo;
    $("shop").textContent = `Bol Khata · ${c.shop_name || c.owner_name || ""}`;
    $("demo-note").hidden = !demo;
  } catch (e) { if (e.message === "unauthorized") return; }
  await refresh();
  if (timer) clearInterval(timer);
  timer = setInterval(refresh, pollMs);
}
$("owner-login").onclick = (e) => { e.preventDefault(); showSetup(""); };
start();   // no token: the server answers with the read-only demo shop, or 401 (then the token form shows)

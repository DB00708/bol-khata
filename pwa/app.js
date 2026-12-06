// Bol Khata PWA: push-to-talk counter + khata screen (plain JS, Open Questions 8).
// Every write sends a fresh op_id (UUIDv4); on 409 in_progress the same request is retried
// every 1 s for up to 10 s (Service Contracts section 1). The read-back text always comes from
// the server; if Gemini TTS audio is missing, the phone speaks the same text (D12).
"use strict";

const $ = (id) => document.getElementById(id);
const USD_INR = 93;
let token = localStorage.getItem("bk_token") || "";
let stream = null, recorder = null, chunks = [], pressAt = 0, captureMs = null, maxTimer = null;
let mode = "owner";            // owner | customer
let proposal = null;           // the open proposal shown on the card
let entryUsd = 0;              // model cost of the entry in progress (turn + confirm calls)
const entryCosts = [];         // INR cost of each entry saved in this session (overlay average)
const RUN_ID = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, "");   // one device test run per page load
const WRITE_TIMEOUT_MS = 25000;      // slow 4G: give up on one action after 25 s, keep the same op_id meanwhile
let wakeLock = null, lastUtterance = null;

// Plain-language label for each error code, so the screen never shows a raw code.
const ERROR_LABEL = {
  offline: "Network nahi hai", unavailable: "Server abhi busy hai", rate_limited: "Thoda ruk kar",
  clip_reused: "Ye awaaz pehle use ho chuki", not_found: "Entry nahi mili", conflict: "Pehle wali entry khuli hai",
  invalid_audio: "Awaaz saaf nahi aayi", invalid: "Dobara koshish kijiye", unauthorized: "Token galat hai",
  proposal_closed: "Entry band ho chuki", expired: "Samay khatam", open_proposal: "Pehle wali entry khuli hai",
};

// ---------------------------------------------------------------- API
async function api(path, opts = {}, timeoutMs = 15000) {
  const headers = Object.assign({ Authorization: `Bearer ${token}` }, opts.headers || {});
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  let res;
  try { res = await fetch(path, Object.assign({}, opts, { headers, signal: ctl.signal })); }
  finally { clearTimeout(timer); }
  if (res.status === 401) { showSetup("Token galat hai. Phir se daaliye."); throw new Error("unauthorized"); }
  return res;
}

async function write(path, makeBody) {
  // Same op_id for retries of this one action.
  const opId = crypto.randomUUID();
  const t0 = performance.now();
  for (let i = 0; i < 11; i++) {
    const left = WRITE_TIMEOUT_MS - (performance.now() - t0);
    if (left < 1000) break;
    let res;
    try {
      res = await api(path, makeBody(opId), left);
    } catch (e) {
      if (e.message === "unauthorized") throw e;
      // Network drop or timeout: the server may have the request already; the same op_id makes a retry safe.
      setStatus(navigator.onLine ? "Network dheema hai, phir koshish..." : "Network nahi hai, phir koshish...");
      await sleep(1500);
      continue;
    }
    const body = await res.json().catch(() => ({}));
    if (res.status === 409 && body.error === "in_progress") { await sleep(1000); continue; }
    if (res.status === 429) { await sleep(1000 * Number(res.headers.get("Retry-After") || 2)); continue; }
    body._status = res.status; body._client_ms = Math.round(performance.now() - t0);
    return body;
  }
  return { _status: 0, error: "offline", text: "Network nahi mila. Entry save nahi hui. Phir se boliye.",
           _client_ms: Math.round(performance.now() - t0) };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const inr = (paise) => {
  const r = Math.abs(paise) / 100;
  return "₹" + r.toLocaleString("en-IN", { maximumFractionDigits: 2 });
};
const balanceLabel = (p) => (p < 0 ? `advance ${inr(-p)}` : `${inr(p)} baaki`);   // D7

// ---------------------------------------------------------------- voice out
function speakable(text) {
  // "₹1,450" -> "1450 rupaye" so hi-IN voices read the amount as a number.
  return (text || "").replace(/₹\s?([\d,]+(?:\.\d+)?)/g, (_, n) => `${n.replace(/,/g, "")} rupaye`);
}

function speak(text) {
  if (!text) return;
  if (!("speechSynthesis" in window)) { setStatus("Is phone par awaaz nahi. Text padhiye."); return; }
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(speakable(text));
  lastUtterance = u;                         // Android Chrome drops speech if the utterance is garbage-collected
  u.onerror = () => setStatus("Awaaz nahi chali. Text padhiye.");
  u.lang = "hi-IN";
  const v = speechSynthesis.getVoices().find((x) => x.lang && x.lang.toLowerCase().startsWith("hi"));
  if (v) u.voice = v;
  u.rate = 1.0;
  speechSynthesis.speak(u);
}

async function play(body) {
  if (body.audio_url && body.tts === "gemini") {
    try {
      const res = await api(body.audio_url);
      if (res.ok) {
        const url = URL.createObjectURL(await res.blob());
        const p = $("player");
        p.src = url;
        await p.play();
        return;
      }
    } catch (e) { /* fall through to browser speech */ }
  }
  speak(body.text);
}

// ---------------------------------------------------------------- recording
function pickMime() {
  const c = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/webm", "audio/ogg"];
  return c.find((m) => window.MediaRecorder && MediaRecorder.isTypeSupported(m)) || "";
}

async function ensureMic() {
  if (stream && stream.getAudioTracks().some((t) => t.readyState === "live")) return true;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
    return true;
  } catch (e) {
    setStatus("Mic ki permission chahiye.");
    return false;
  }
}

async function startRec(ev) {
  ev.preventDefault();
  if (recorder && recorder.state === "recording") return;
  pressAt = performance.now();
  keepAwake();
  const hadMic = !!stream;
  if (!(await ensureMic())) return;
  if (!hadMic && performance.now() - pressAt > 800) {    // the permission prompt took this press
    setStatus("Mic tayyar. Ab button dabaye rakhiye aur boliye.");
    return;
  }
  const mime = pickMime();
  if (!mime) { setStatus("Ye browser opus record nahi karta. Chrome ya Firefox use kijiye."); return; }
  chunks = [];
  recorder = new MediaRecorder(stream, { mimeType: mime, audioBitsPerSecond: 24000 });
  recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
  recorder.onstart = () => { captureMs = Math.round(performance.now() - pressAt); };
  recorder.onstop = onRecorded;
  recorder.start();
  $("ptt").classList.add("recording");
  $("ptt-label").textContent = "Bol rahe hain... chhodiye to bhejein";
  maxTimer = setTimeout(stopRec, 15000);                    // contract: <= 15 s
}

function stopRec() {
  clearTimeout(maxTimer);
  if (recorder && recorder.state === "recording") recorder.stop();
  $("ptt").classList.remove("recording");
}

async function onRecorded() {
  const held = performance.now() - pressAt;
  setPttLabel();
  if (held < 400) { setStatus("Thoda der dabaye rakhiye."); return; }
  const type = recorder.mimeType.split(";")[0];
  const blob = new Blob(chunks, { type });
  const ext = type.includes("ogg") ? "ogg" : "webm";
  $("ptt").disabled = true;
  setStatus("Bhej rahe hain...");
  try {
    if (mode === "customer" && proposal) await sendConfirm(blob, type, ext);
    else await sendTurn(blob, type, ext);
  } catch (e) {
    if (e.message !== "unauthorized") showCard("retry", "Kuch gadbad hui", "Entry save nahi hui. Phir se boliye.", "");
  } finally {
    $("ptt").disabled = false;
    setStatus("");
  }
}

function form(blob, type, ext, opId) {
  const f = new FormData();
  f.append("audio", new File([blob], `clip.${ext}`, { type }));
  f.append("op_id", opId);
  return { method: "POST", body: f };
}

// ---------------------------------------------------------------- flows
async function sendTurn(blob, type, ext) {
  const body = await write("/v1/turns", (op) => form(blob, type, ext, op));
  overlay(body, "start", "turn");
  if (body._status !== 200) return showError(body);
  if (body.kind === "proposal") {
    proposal = body.proposal;
    const p = proposal;
    const what = p.type === "CREDIT" ? `${inr(p.amount_paise)} · ${p.item}` : `${inr(p.amount_paise)} mile`;
    showCard("proposal", p.customer.name, what, body.text);
    if (p.type === "CREDIT") {
      setMode("customer");
      setActions([["Bina proof save", "secondary", saveUnconfirmed], ["Cancel", "no", reset]]);
    } else {
      setActions([["Haan", "yes", () => decide(true)], ["Nahi", "no", () => decide(false)]]);
    }
  } else if (body.kind === "clarify") {
    showCard("clarify", "Kaunsa customer?", body.text, "");
  } else {
    showCard("answer", "", body.text, "");
  }
  play(body);
}

async function sendConfirm(blob, type, ext) {
  const body = await write(`/v1/proposals/${proposal.id}/confirm`, (op) => form(blob, type, ext, op));
  overlay(body, body._status === 200 && body.outcome === "committed" ? "saved" : "", "confirm");
  if (body._status === 200 && body.outcome === "committed") {
    showCard("committed", proposal.customer.name, "Ho gaya ✓", body.text);
    reset(false);
  } else if (body._status === 200 && (body.outcome === "retry" || body.outcome === "mismatch")) {
    showCard("retry", proposal.customer.name, body.text, "Customer phir se boliye");
  } else if (body._status === 200 && body.outcome === "rejected") {
    showCard("error", proposal.customer.name, body.text, "");
    reset(false);
  } else {
    showError(body);
    // A reused clip leaves the proposal open: the customer can simply speak again.
    if (body._status === 404 || (body._status === 409 && body.error !== "clip_reused")) reset(false);
  }
  play(body);
}

async function saveUnconfirmed() {
  const body = await write(`/v1/proposals/${proposal.id}/save-unconfirmed`,
    (op) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ op_id: op }) }));
  overlay(body, body._status === 200 ? "saved" : "", "save");
  if (body._status === 200) showCard("committed", proposal.customer.name, "Saved (bina proof)", body.text);
  else showError(body);
  play(body);
  reset(false);
}

async function decide(yes) {
  const body = await write(`/v1/proposals/${proposal.id}/owner-decision`,
    (op) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ op_id: op, yes }) }));
  overlay(body, body._status === 200 && body.outcome === "committed" ? "saved" : "", "decide");
  if (body._status === 200) showCard(body.outcome === "committed" ? "committed" : "error", proposal.customer.name,
    body.outcome === "committed" ? "Ho gaya ✓" : "Nahi likha", body.text);
  else showError(body);
  play(body);
  reset(false);
}

function showError(body) {
  const text = body.text || (body._status === 503 ? "Abhi save nahi hua. Thodi der mein phir boliye." : "Phir se boliye.");
  showCard(body._status === 0 || body._status >= 500 ? "retry" : "error",
           ERROR_LABEL[body.error] || (body._status >= 500 ? "Server abhi busy hai" : "Dobara koshish kijiye"), text, "");
  speak(text);
}

// ---------------------------------------------------------------- UI helpers
function showCard(kind, who, what, say) {
  $("card").className = `card ${kind}`;
  $("who").textContent = who || "";
  $("what").textContent = what || "";
  $("say").textContent = say || "";
}
function setActions(list) {
  const el = $("actions");
  el.innerHTML = "";
  for (const [label, cls, fn] of list) {
    const b = document.createElement("button");
    b.textContent = label; b.className = cls; b.onclick = fn;
    el.appendChild(b);
  }
}
function setMode(m) { mode = m; $("ptt").classList.toggle("customer", m === "customer"); setPttLabel(); }
function setPttLabel() {
  $("ptt-label").textContent = mode === "customer" ? "Customer: dabaye rakhiye, \"Haan\" boliye" : "Dabaye rakhiye, boliye";
}
function reset(clearCard = true) {
  proposal = null; setMode("owner"); setActions([]);
  if (clearCard) showCard("idle", "Button dabakar boliye", "", "");
}
function setStatus(t) { $("status").textContent = t || ""; }

// Demo overlay. phase: "start" opens a new entry, "saved" closes it, "" adds to the open one.
function overlay(body, phase = "", step = "") {
  const t = body.timings_ms || {};
  const parts = [];
  if (captureMs != null) parts.push(`capture ${captureMs}`);
  for (const k of ["receipt", "upload", "customers", "model_sent_at", "agent", "verifier", "commit", "tts"])
    if (t[k] != null) parts.push(`${k} ${t[k]}`);
  if (t.total != null) parts.push(`server ${t.total}`);
  if (body._client_ms != null) parts.push(`round-trip ${body._client_ms}`);
  const line = parts.join(" · ") + " ms";
  if (phase === "start") entryUsd = 0;
  $("overlay").hidden = false;
  $("ov-lat").textContent = body._client_ms != null ? `${(body._client_ms / 1000).toFixed(1)} s` : "-";
  const rs = (usd) => `₹${(usd * USD_INR).toFixed(2)}`;
  api("/v1/usage/last-turn").then((r) => r.json()).then((u) => {
    const calls = (u.calls || []).map((c) =>
      `${c.hedge ? "hedge " : ""}${c.model} ${c.latency_ms}ms ${c.result} ₹${((c.cost_usd || 0) * USD_INR).toFixed(3)}`);
    const total = (u.calls || []).reduce((s, c) => s + (c.cost_usd || 0), 0);
    entryUsd += total;
    if (phase === "saved") entryCosts.push(entryUsd * USD_INR);
    $("ov-entry").textContent = rs(entryUsd);
    runlog(step, body, total * USD_INR);
    $("ov-avg").textContent = entryCosts.length
      ? `₹${(entryCosts.reduce((a, b) => a + b, 0) / entryCosts.length).toFixed(2)}` : "-";
    $("ov-detail").textContent = `${line}\n${calls.join("\n")}` +
      (calls.length ? `\nturn ₹${(total * USD_INR).toFixed(3)} · entry ₹${(entryUsd * USD_INR).toFixed(3)} (≈ ${USD_INR} ₹/$)` : "") +
      `\nentries saved: ${entryCosts.length}` + (body.tts ? `\nvoice: ${body.tts} (${body.tts_reason})` : "");
  }).catch(() => { $("ov-detail").textContent = line; runlog(step, body, null); });
}

// One row per step to shops/{shop}/runlog (scripts/export_runlog.py writes the run file). Best effort.
function runlog(step, body, costInr) {
  if (!step) return;
  const timings = {};
  for (const [k, v] of Object.entries(body.timings_ms || {})) if (Number.isFinite(v)) timings[k] = Math.round(v);
  const row = {
    run_id: RUN_ID, step, status: body._status || 0, outcome: body.outcome || null, kind: body.kind || null,
    text: (body.text || "").slice(0, 300), capture_ms: captureMs, client_ms: body._client_ms ?? null,
    timings_ms: timings, cost_inr: costInr == null ? null : Math.round(costInr * 1000) / 1000, tts: body.tts || null,
    net: (navigator.connection && navigator.connection.effectiveType) || null,
    device: navigator.userAgent.replace(/^.*?\(([^)]*)\).*$/, "$1").slice(0, 80),
  };
  api("/v1/runlog", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(row) })
    .catch(() => {});
}

// Keep the screen on during the demo (Screen Wake Lock API; released by the browser when hidden).
async function keepAwake() {
  if (!("wakeLock" in navigator) || (wakeLock && !wakeLock.released)) return;
  try { wakeLock = await navigator.wakeLock.request("screen"); } catch (e) { /* not allowed now: ignore */ }
}
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && wakeLock) keepAwake(); });

function showNet() {
  $("net").hidden = navigator.onLine;
}
window.addEventListener("online", showNet);
window.addEventListener("offline", showNet);

// ---------------------------------------------------------------- khata
async function loadKhata() {
  const res = await api("/v1/customers");
  const list = await res.json();
  const ul = $("customers");
  ul.innerHTML = "";
  $("entries").innerHTML = "";
  for (const c of list) {
    const li = document.createElement("li");
    li.innerHTML = `<span></span><span class="bal ${c.balance_paise < 0 ? "adv" : ""}"></span>`;
    li.children[0].textContent = c.name;
    li.children[1].textContent = balanceLabel(c.balance_paise);
    li.onclick = () => loadEntries(c);
    ul.appendChild(li);
  }
}

async function loadEntries(c) {
  const res = await api(`/v1/customers/${encodeURIComponent(c.id)}/entries?limit=20`);
  const rows = await res.json();
  const box = $("entries");
  box.innerHTML = `<h3></h3>`;
  box.firstChild.textContent = `${c.name}: ${balanceLabel(c.balance_paise)}`;
  if (!rows.length) box.insertAdjacentHTML("beforeend", `<p class="muted">Koi entry nahi.</p>`);
  for (const e of rows) {
    const d = document.createElement("div");
    d.className = "entry";
    const label = e.type === "CREDIT" ? `${inr(e.amount_paise)} · ${e.item}` : `${inr(e.amount_paise)} mile`;
    d.innerHTML = `<div class="top"><span></span><span></span></div><div class="meta"></div>`;
    d.querySelector(".top").children[0].textContent = `#${e.seq} ${label}`;
    d.querySelector(".top").children[1].textContent =
      (e.proof_status || "") + (e.dispute_status === "DISPUTED" ? " · Aapatti (disputed)" : "");
    if (e.dispute_status === "DISPUTED") d.classList.add("disputed");
    d.querySelector(".meta").textContent = `${(e.committed_at || "").replace("T", " ").slice(0, 16)} UTC · hash ${String(e.entry_hash).slice(0, 12)}…`;
    for (const [lbl, sha] of [["Owner ki awaaz", e.owner_clip_sha256], ["Customer ki awaaz", e.customer_clip_sha256]]) {
      if (!sha) continue;
      const b = document.createElement("button");
      b.textContent = `▶ ${lbl}`;
      b.onclick = () => playClip(sha);
      d.appendChild(b);
    }
    box.appendChild(d);
  }
}

async function playClip(sha) {
  const res = await api(`/v1/clips/${sha}?format=json`);
  if (!res.ok) return speak("Recording nahi mili.");
  const { url } = await res.json();
  const p = $("player");
  p.src = url;
  p.play().catch(() => {});
}

async function verifyChain() {
  const r = await (await api("/v1/shop/verify-chain")).json();
  $("verify-out").textContent = r.ok ? `✓ ${r.entries} entries, chain theek hai` : `✗ seq ${r.first_bad_seq} pe gadbad`;
}

// ---------------------------------------------------------------- customer payment claims
// "Maine pay kar diya" on WhatsApp makes a claim; it never changes the balance until the owner says Haan.
async function loadClaims() {
  if (!token || $("counter").hidden) return;
  let list = [];
  try { const r = await api("/v1/claims", {}, 5000); if (r.ok) list = await r.json(); } catch (_) { return; }
  const box = $("claims");
  box.innerHTML = "";
  for (const c of list) {
    const d = document.createElement("div");
    d.className = "card claim";
    d.innerHTML = `<div class="say"></div><div class="actions"><button class="primary">Haan</button><button class="secondary">Nahi</button></div>`;
    d.querySelector(".say").textContent = c.text;
    const [yes, no] = d.querySelectorAll("button");
    const go = async (ans) => {
      yes.disabled = no.disabled = true;
      const body = await write(`/v1/claims/${encodeURIComponent(c.customer_id)}/decision`,
        (op) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ op_id: op, yes: ans }) }));
      if (body._status === 200 && body.outcome === "committed") showCard("committed", c.name, "Ho gaya ✓", body.text);
      play(body);
      loadClaims();
    };
    yes.onclick = () => go(true);
    no.onclick = () => go(false);
    box.appendChild(d);
  }
}
setInterval(loadClaims, 5000);

// ---------------------------------------------------------------- setup
function showSetup(msg) {
  $("setup").hidden = false;
  document.querySelectorAll(".view").forEach((v) => (v.hidden = true));
  $("setup-msg").textContent = msg || "";
}
$("save-token").onclick = async () => {
  token = $("token").value.trim();
  $("token").value = "";
  const res = await fetch("/v1/customers", { headers: { Authorization: `Bearer ${token}` } });
  if (!res.ok) return showSetup("Token galat hai.");
  localStorage.setItem("bk_token", token);
  $("setup").hidden = true;
  $("counter").hidden = false;
};

document.querySelectorAll(".tab").forEach((t) => (t.onclick = () => {
  document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("active", x === t));
  document.querySelectorAll(".view").forEach((v) => (v.hidden = v.id !== t.dataset.view));
  if (t.dataset.view === "khata") loadKhata();
}));

const ptt = $("ptt");
ptt.addEventListener("pointerdown", startRec);
ptt.addEventListener("pointerup", stopRec);
ptt.addEventListener("pointercancel", stopRec);
ptt.addEventListener("pointerleave", () => recorder && recorder.state === "recording" && stopRec());
ptt.addEventListener("contextmenu", (e) => e.preventDefault());
$("overlay").addEventListener("click", () => { $("ov-detail").hidden = !$("ov-detail").hidden; });
$("verify").onclick = verifyChain;
if ("speechSynthesis" in window) speechSynthesis.getVoices();      // load voices early
showNet();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
if (!token) showSetup(); else reset();

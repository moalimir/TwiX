// TwiX operator console. All scraped and drafted text is untrusted: render it with
// textContent only (the h() helper never sets innerHTML).
"use strict";

const TOKEN_KEY = "twix-token";
const fromHash = new URLSearchParams(location.hash.slice(1)).get("token");
if (fromHash) {
  localStorage.setItem(TOKEN_KEY, fromHash);
  history.replaceState(null, "", location.pathname);
}
const token = localStorage.getItem(TOKEN_KEY) || "";
// Pasting a fresh startup URL into an open tab only changes the hash; reload to pick up its token.
window.addEventListener("hashchange", () => location.reload());

const state = {
  view: "overview", overview: null, queue: [], scope: "open", selected: null, lookup: null,
  activityTab: "decided", draftDirty: false, pendingActions: 0, alerts: localStorage.getItem("twix-alerts") === "on",
  seen: null, authFailed: false, ask: null, askText: "", askBad: null, expanded: new Set(), activityQuery: "", openLogs: new Set(), settingsSection: "Discovery", settingsQuery: "",
};
const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
function s(tag, attrs = {}) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}

async function api(path, body) {
  const opts = { headers: { "X-TwiX-Token": token } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401) state.authFailed = true;
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function toast(message, kind = "ok") {
  const el = h("div", { class: `toast ${kind}`, role: kind === "bad" ? "alert" : "status" }, message);
  $("toasts").append(el);
  setTimeout(() => el.remove(), kind === "bad" ? 8000 : 4500);
}

// Only emergency stops may start while another mutation is pending.
async function act(path, body, { quiet = false } = {}) {
  const stop = path === "/api/control/pause" || path === "/api/control/killswitch";
  if (state.pendingActions && !stop) return null;
  state.pendingActions++;
  document.body.classList.add("busy");
  try {
    const res = await api(path, body);
    if (!quiet) toast(res.message || "Done");
    return res;
  } catch (e) {
    toast(e.message, "bad");
    return null;
  } finally {
    state.pendingActions--;
    document.body.classList.toggle("busy", state.pendingActions > 0);
    await refresh();
  }
}

// ---- formatting ----
function parseTime(v) {
  if (!v) return null;
  const t = String(v).replace(" ", "T");
  const d = new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(t) ? t : t + "Z");
  return isNaN(d) ? null : d;
}
function fmtSpan(m) { return m < 60 ? `${m} min` : m < 2880 ? `${Math.round(m / 60)} h` : `${Math.round(m / 1440)} d`; }
function ago(v) {
  const d = parseTime(v);
  if (!d) return "—";
  const m = Math.round((Date.now() - d) / 60000);
  if (Math.abs(m) < 1) return "just now";
  return m < 0 ? `in ${fmtSpan(-m)}` : `${fmtSpan(m)} ago`;
}
function local(v) { const d = parseTime(v); return d ? d.toLocaleString() : "—"; }
const num = (v, digits = 1) => (v === null || v === undefined ? "n/a" : Number(v).toFixed(digits));
const pct = (v) => (v === null || v === undefined ? "n/a" : `${v}%`);
const MODE_KIND = { ACTIVE: "ok", AWAY: "warn", PAUSED: "bad" };
const STATUS_KIND = { PENDING_REVIEW: "accent", HELD: "warn", AUTO_RELEASED: "accent", APPROVED: "ok", DRY_RUN: "ok",
  EXECUTED: "ok", REJECTED: "", EXPIRED: "", EXECUTING: "warn", EXECUTION_UNKNOWN: "bad", FAILED: "bad" };
const chip = (text, kind = "") => h("span", { class: `chip ${kind}` }, text);
const openCount = (o) => (o.queue.PENDING_REVIEW || 0) + (o.queue.HELD || 0) + (o.queue.AUTO_RELEASED || 0);

// ---- shared cards ----
function kpi(label, value, foot) {
  return h("div", { class: "card kpi" }, h("div", { class: "kpi-label" }, label),
    h("div", { class: "kpi-value" }, value), h("div", { class: "kpi-foot" }, foot));
}
function meter(name, remaining, budget) {
  const used = Math.max(0, budget - remaining);
  const fill = h("div", { class: `meter-fill ${budget && remaining / budget < 0.25 ? "low" : ""}` });
  fill.style.width = `${budget ? Math.min(100, (used / budget) * 100) : 0}%`;
  return h("div", { class: "meter" },
    h("div", { class: "meter-head" }, h("span", {}, name), h("span", { class: "faint" }, `${used} used · ${remaining} left of ${budget}`)),
    h("div", { class: "meter-track", role: "img", "aria-label": `${name}: ${used} of ${budget} used` }, fill));
}
function kv(pairs) { return h("dl", { class: "kv" }, pairs.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])); }
function card(title, ...body) { return h("div", { class: "card" }, h("div", { class: "card-title" }, title), ...body); }
function emptyCard(text) { return h("div", { class: "card empty" }, text); }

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

// ---- chrome ----
function renderChrome(o) {
  const pill = $("mode-pill");
  pill.className = `pill ${MODE_KIND[o.mode] || ""}`;
  pill.textContent = o.mode;
  const dp = $("dispatch-pill");
  dp.className = `pill pill-outline ${o.live ? "bad" : "info"}`;
  dp.textContent = o.live ? "LIVE DISPATCH" : "DRY RUN";
  const paused = o.mode === "PAUSED";
  $("btn-pause").disabled = paused;
  $("btn-resume").disabled = !paused;
  for (const id of ["mode-active", "mode-away"]) {
    const b = $(id);
    b.disabled = paused;
    b.classList.toggle("active", !paused && o.mode === b.dataset.mode);
  }
  const problems = [];
  if (o.breaker_reason) problems.push(`Breaker tripped: ${o.breaker_reason}. Fix the cause, then Resume.`);
  if (o.unresolved.length) problems.push(`Action #${o.unresolved.join(", #")} awaits reconciliation (Compose → Reconcile).`);
  $("banner").hidden = !problems.length;
  $("banner").textContent = problems.join("  ·  ");
  const open = openCount(o);
  $("badge-review").hidden = !open;
  $("badge-review").textContent = open;
  document.title = `${open ? `(${open}) ` : ""}${paused ? "⏸ " : ""}TwiX · Control`;
}

function setConn(ok, text) {
  $("conn-dot").className = `dot ${ok ? "ok" : "bad"}`;
  $("conn-text").textContent = text;
}

// Desktop notifications: new drafts, items about to expire, and breaker trips.
function notify(o) {
  const now = { open: openCount(o), breaker: o.breaker_reason, expiring: o.expiring_soon, unresolved: o.unresolved.length };
  const prev = state.seen;
  state.seen = now;
  if (!prev || !state.alerts || Notification.permission !== "granted") return;
  const say = (title, body) => new Notification(title, { body, tag: title });
  if (now.breaker && now.breaker !== prev.breaker) say("TwiX paused", `Breaker: ${now.breaker}`);
  if (now.open > prev.open) say("New draft to review", `${now.open} item(s) awaiting review`);
  if (now.expiring > prev.expiring) say("Draft expiring soon", `${now.expiring} item(s) expire within 30 minutes`);
  if (now.unresolved > prev.unresolved) say("Action needs reconciliation", "Check the primary account, then reconcile");
}

function renderAlertsButton() {
  const b = $("btn-alerts");
  const supported = "Notification" in window;
  b.disabled = !supported;
  b.textContent = !supported ? "Alerts unsupported" : state.alerts && Notification.permission === "granted" ? "Alerts on" : "Enable alerts";
  b.classList.toggle("btn-ok", state.alerts && supported && Notification.permission === "granted");
}

// ---- views ----
const VIEWS = {
  overview: { title: "Overview", sub: "Live state of discovery, review, dispatch and audits", render: renderOverview },
  ask: { title: "Ask", sub: "Describe what you want; the model proposes allow-listed commands you confirm", render: renderAsk },
  review: { title: "Review", sub: "Approve, edit, hold or drop drafts · keys J/K, A, E, H, D", render: renderReview },
  reports: { title: "Reports", sub: "Throughput, acceptance, quality, breakers, strategy and audience", render: renderReports },
  activity: { title: "Activity", sub: "Decisions, ledger, audits, discovery, outcomes and candidates", render: renderActivity },
  compose: { title: "Compose", sub: "Originals, media, drafts, engagement, warm-up responses, reconciliation", render: renderCompose },
  health: { title: "Health & runs", sub: "Probes, one-shot discovery and audit runs, and the discovery session", render: renderHealth },
  settings: { title: "Settings", sub: "Discovery, schedule, budgets, gate, models, content, learning and audits", render: renderSettings },
};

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

function renderOverview(el) {
  const o = state.overview;
  if (!o) return el.append(emptyCard("Loading…"));
  const writes = o.caps.find((c) => c.name === "writes") || { remaining: 0, budget: 0 };
  const st = o.stats;
  const next = parseTime(o.next_dispatch_at);
  el.classList.add("stack");
  el.append(
    o.notices.length ? h("div", { class: "notices" }, o.notices.map((n) => h("div", { class: "notice" }, n))) : null,
    h("div", { class: "grid grid-4" },
      kpi("Awaiting review", openCount(o), `${o.queue.HELD || 0} held · ${o.expiring_soon} expiring within 30 min`),
      kpi("Discovered (24h)", o.discovery.posts_24h, `last write ${ago(o.discovery.last_ingest)}`),
      kpi("Writes left (24h)", `${writes.remaining}/${writes.budget}`, `${st.spent_24h} actions spent today`),
      kpi("Net followers (14d)", st.follower_delta ?? "n/a",
        o.primary_followers != null ? `${o.primary_followers} followers · ${ago(o.primary_sampled_at)}` : "primary account not sampled")),
    h("div", { class: "grid grid-3" },
      h("div", { class: "card" }, h("div", { class: "card-title" }, "Rolling 24h budget", chip(o.mode, MODE_KIND[o.mode])),
        o.caps.map((c) => meter(c.name, c.remaining, c.budget))),
      card("System", kv([
        ["Dispatch", o.live ? "Live" : "Dry run"],
        ["Auto-release", o.auto_release ? "On" : "Off"],
        ["Auditor", o.auditor_fresh ? "Fresh" : "Stale or unavailable"],
        ["Last audit", o.last_audit ? `${o.last_audit.kind} · ${o.last_audit.result ?? ""} · ${ago(o.last_audit.sampled_at)}` : "pending"],
        ["Next dispatch", !next ? "—" : next < Date.now() ? "due on next tick" : ago(o.next_dispatch_at)],
        ["Last operator action", ago(o.last_human)],
        ["Evergreen buffer", `${o.evergreen.buffer}/${o.evergreen.target}`],
        ["Model", `${o.llm.provider} · ${o.llm.model}`],
      ])),
      card("Growth", kv([
        ["Writes 24h / 7d", `${st.writes_24h} / ${st.writes_7d}`],
        ["Follows 24h / 7d", `${st.follows_24h} / ${st.follows_7d}`],
        ["Warm-ups 24h / 7d", `${st.warmups_24h} / ${st.warmups_7d}`],
        ["Unfollows 24h / 7d", `${st.unfollows_24h} / ${st.unfollows_7d}`],
        ["Follow-back at 14d", st.followback_pct != null ? `${st.followback_pct}% (${st.followback_checked})` : "n/a"],
        ["Replies engaged at 24h", st.engagement_rate_pct != null ? `${st.engagement_rate_pct}% (${st.replies_sampled})` : "n/a"],
      ]))),
    h("div", { class: "grid grid-2" },
      card("Queue by status", Object.keys(o.queue).length
        ? h("div", { class: "list" }, Object.entries(o.queue).map(([k, v]) =>
            h("div", { class: "list-row" }, chip(k, STATUS_KIND[k] || ""), h("strong", { class: "qitem-id" }, v))))
        : h("div", { class: "empty" }, "Queue is empty")),
      card("Recent breakers", o.breakers.length
        ? h("div", { class: "list" }, o.breakers.map((b) =>
            h("div", { class: "list-row" }, h("span", { class: "dot bad" }), h("span", {}, b.result), h("span", { class: "qitem-id" }, ago(b.sampled_at)))))
        : h("div", { class: "empty" }, "No breaker trips recorded"))),
  );
}

// ---- review ----
function selectedRow() {
  return state.queue.find((r) => r.id === state.selected) || (state.lookup && state.lookup.id === state.selected ? state.lookup : null);
}

function renderReview(el) {
  const lookupInput = h("input", { class: "input-inline", placeholder: "Open #id", inputmode: "numeric", "aria-label": "Open queue item by ID" });
  lookupInput.addEventListener("keydown", async (e) => {
    if (e.key !== "Enter") return;
    const id = Number(lookupInput.value.replace("#", ""));
    if (!Number.isInteger(id) || id <= 0) return toast("Enter a queue item ID", "bad");
    try {
      state.lookup = await api(`/api/queue/${id}`);
      state.selected = id;
      state.draftDirty = false;
      render();
    } catch (err) { toast(err.message, "bad"); }
  });
  el.append(h("div", { class: "toolbar" },
    h("div", { class: "tabs" }, [["open", "Open"], ["recent", "Recent (all statuses)"]].map(([k, label]) =>
      h("button", { class: `tab ${state.scope === k ? "active" : ""}`, onclick: async () => { state.scope = k; await refresh(true); } }, label))),
    h("span", { class: "spacer" }), lookupInput));
  if (!state.queue.length && !state.lookup) {
    return el.append(emptyCard(state.scope === "open" ? "Nothing to review. New drafts appear here and in Telegram." : "No queue items yet."));
  }
  if (!selectedRow()) state.selected = state.queue[0]?.id ?? state.lookup?.id;
  const items = state.lookup && !state.queue.some((r) => r.id === state.lookup.id) ? [state.lookup, ...state.queue] : state.queue;
  const list = h("div", { class: "qlist" }, items.map((r) =>
    h("button", { class: `qitem ${r.id === state.selected ? "active" : ""}`, onclick: () => select(r.id) },
      h("div", { class: "qitem-head" }, chip(r.media_count ? `${r.action_type} + media` : r.action_type, "accent"), chip(`T${r.autonomy_tier}`),
        r.status !== "PENDING_REVIEW" ? chip(r.status, STATUS_KIND[r.status]) : null,
        r.injection_flag ? chip("INJECTION", "bad") : null, h("span", { class: "qitem-id" }, `#${r.id}`)),
      h("div", { class: "qitem-text" }, r.content || r.target_user_id || r.target_tweet_id || "—"),
      r.expires_at && ["PENDING_REVIEW", "HELD", "AUTO_RELEASED"].includes(r.status) ? h("div", { class: "kpi-foot" }, `expires ${ago(r.expires_at)}`) : null)));
  el.append(h("div", { class: "review" }, list, h("div", { id: "detail" })));
  renderDetail();
}

function select(id) {
  if (state.draftDirty && !confirm("Discard unsaved edits?")) return;
  state.selected = id;
  state.draftDirty = false;
  render();
}

async function loadThumbs(r, box) {
  for (let i = 0; i < r.media_count; i++) {
    try {
      const res = await fetch(`/api/queue/${r.id}/media/${i}`, { headers: { "X-TwiX-Token": token } });
      if (!res.ok) throw new Error();
      const img = h("img", { alt: `Attachment ${i + 1} of draft #${r.id}` });
      img.src = URL.createObjectURL(await res.blob());
      img.addEventListener("load", () => URL.revokeObjectURL(img.src), { once: true });
      box.append(img);
    } catch { box.append(chip(`Attachment ${i + 1} unavailable`, "bad")); }
  }
}

function renderDetail() {
  const box = $("detail");
  if (!box) return;
  box.replaceChildren();
  const r = selectedRow();
  if (!r) return;
  const open = ["PENDING_REVIEW", "HELD", "AUTO_RELEASED"].includes(r.status);
  const c = h("div", { class: "card" });
  c.append(h("div", { class: "card-title" }, h("span", {}, `#${r.id} · ${r.action_type} · ${r.source}`), chip(r.status, STATUS_KIND[r.status])));

  if (r.src_text) {
    const replies = Array.isArray(r.src_replies) ? r.src_replies : [];
    c.append(h("div", { class: "source" },
      h("div", { class: "source-head" }, chip("Untrusted source", "warn"), h("strong", {}, `@${r.src_author || "unknown"}`),
        r.src_followers != null ? h("span", {}, `${r.src_followers} followers`) : null,
        h("span", { class: "qitem-id" }, ago(r.src_posted_at))),
      r.src_bio ? h("div", { class: "reply" }, r.src_bio) : null,
      h("div", { class: "source-text" }, r.src_text),
      replies.length ? h("div", { class: "replies" }, replies.map((p) => h("div", { class: "reply" }, h("strong", {}, `@${p.handle || "?"} `), p.text || ""))) : null));
  }
  if (r.source_url) {
    c.append(h("div", { class: "section-label" }, "Cited source"),
      h("div", { class: "source" }, h("div", { class: "mono" }, r.source_url),
        r.source_excerpt ? h("div", { class: "source-text subtle" }, r.source_excerpt) : null));
  }
  const xLink = r.target_tweet_id ? `https://x.com/i/status/${encodeURIComponent(r.target_tweet_id)}`
    : r.target_user_id ? `https://x.com/i/user/${encodeURIComponent(r.target_user_id)}` : null;
  c.append(h("div", { class: "details" }, (r.details || []).filter((d) => !d.startsWith("https://")).map((d) => chip(d)),
    r.scheduled_for ? chip(`Scheduled ${local(r.scheduled_for)}`) : null,
    r.strategy ? chip(`Play: ${r.strategy}`) : null,
    r.executed_tweet_id ? h("a", { class: "chip ok", href: `https://x.com/i/status/${encodeURIComponent(r.executed_tweet_id)}`, target: "_blank", rel: "noopener noreferrer" }, "Posted ↗") : null,
    xLink ? h("a", { class: "chip accent", href: xLink, target: "_blank", rel: "noopener noreferrer" }, "Open target on X ↗") : null));
  if (r.media_count) {
    const thumbs = h("div", { class: "thumbs" });
    c.append(thumbs);
    loadThumbs(r, thumbs);
  }

  let editor = null;
  if (r.content !== null) {
    c.append(h("div", { class: "section-label" }, r.action_type === "thread" ? "Thread (review only)" : "Draft"));
    const count = h("span", { class: "count" });
    editor = h("textarea", { class: "editor", id: "editor", spellcheck: "true", value: r.content, readonly: !open, "aria-label": "Draft text" });
    const update = () => {
      const n = [...editor.value].length;
      count.textContent = `${n} / 280`;
      count.classList.toggle("over", n > 280 && r.action_type !== "thread");
    };
    let held = false;
    editor.addEventListener("input", async () => {
      state.draftDirty = editor.value !== r.content;
      update();
      // Like Telegram's Edit button: hold the item so nothing dispatches the old text mid-edit.
      if (!held && ["PENDING_REVIEW", "AUTO_RELEASED"].includes(r.status)) {
        held = true;
        try { await api(`/api/queue/${r.id}/hold`, {}); r.status = "HELD"; } catch { held = false; }
      }
    });
    update();
    c.append(editor, h("div", { class: "editor-foot" }, h("span", {}, open ? "Editing holds the item. Saved edits stay Tier 3 and need approval." : "Closed item, read only."), count));
  }
  if (r.linter_flags && r.linter_flags !== "[]") c.append(h("div", { class: "hint" }, `Lint: ${r.linter_flags}`));
  if (open) {
    c.append(h("div", { class: "actions" },
      h("button", { class: "btn btn-ok", disabled: !r.can_approve, onclick: approveSelected }, "Approve ", h("span", { class: "kbd" }, "A")),
      editor ? h("button", { class: "btn", onclick: saveEdit }, "Save edit ", h("span", { class: "kbd" }, "E")) : null,
      h("button", { class: "btn", disabled: r.status === "HELD", onclick: () => queueAct("hold") }, "Hold ", h("span", { class: "kbd" }, "H")),
      h("button", { class: "btn btn-danger", onclick: () => queueAct("drop") }, "Drop ", h("span", { class: "kbd" }, "D"))));
  }
  box.append(c);
}

async function approveSelected() {
  const r = selectedRow();
  if (!r || !r.can_approve) return;
  if (state.draftDirty) return toast("Save the edit first, then approve the saved text.", "bad");
  await act(`/api/queue/${r.id}/approve`, { revision: r.revision });
}
async function saveEdit() {
  const r = selectedRow();
  const editor = $("editor");
  if (!r || !editor) return;
  const res = await act(`/api/queue/${r.id}/edit`, { text: editor.value });
  if (res) state.draftDirty = false;
}
async function queueAct(action) {
  const r = selectedRow();
  if (!r) return;
  if (action === "drop" && !confirm(`Drop #${r.id}?`)) return;
  if (await act(`/api/queue/${r.id}/${action}`, {})) state.draftDirty = false;
}

document.addEventListener("keydown", (e) => {
  if (state.view !== "review" || e.metaKey || e.ctrlKey || e.altKey) return;
  if (["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName)) {
    if (e.key === "Escape") document.activeElement.blur();
    return;
  }
  const i = state.queue.findIndex((r) => r.id === state.selected);
  const key = e.key.toLowerCase();
  if (key === "j" && i < state.queue.length - 1) select(state.queue[i + 1].id);
  else if (key === "k" && i > 0) select(state.queue[i - 1].id);
  else if (key === "a") approveSelected();
  else if (key === "e") { e.preventDefault(); $("editor")?.focus(); }
  else if (key === "h") queueAct("hold");
  else if (key === "d") queueAct("drop");
});

// ---- charts (single hue per chart; small multiples instead of a multi-series legend) ----
function showTip(e, text) {
  const t = $("tooltip");
  t.textContent = text;
  t.hidden = false;
  t.style.left = `${Math.min(window.innerWidth - 180, e.clientX + 12)}px`;
  t.style.top = `${e.clientY - 34}px`;
}
function hideTip() { $("tooltip").hidden = true; }

function barChart(points, label) {
  const W = 280, H = 96, n = points.length, gap = 2;
  const max = Math.max(1, ...points.map((p) => p.value));
  const bw = (W - gap * (n - 1)) / n;
  const svg = s("svg", { viewBox: `0 0 ${W} ${H + 16}`, role: "img", "aria-label": `${label}: ${points.map((p) => `${p.date} ${p.value}`).join(", ")}` });
  svg.append(s("line", { class: "axis", x1: 0, x2: W, y1: H + 0.5, y2: H + 0.5 }));
  points.forEach((p, i) => {
    const x = i * (bw + gap);
    const bh = p.value ? Math.max(3, (p.value / max) * (H - 4)) : 0;
    const bar = s("rect", { class: "bar", x, y: H - bh, width: bw, height: bh, rx: Math.min(3, bw / 2) });
    const hit = s("rect", { class: "hit", x: x - gap / 2, y: 0, width: bw + gap, height: H });
    hit.addEventListener("mousemove", (e) => { bar.classList.add("hover"); showTip(e, `${p.date} · ${p.value} ${label.toLowerCase()}`); });
    hit.addEventListener("mouseleave", () => { bar.classList.remove("hover"); hideTip(); });
    svg.append(bar, hit);
  });
  const tick = (x, text, anchor) => { const t = s("text", { class: "tick", x, y: H + 13, "text-anchor": anchor }); t.textContent = text; return t; };
  svg.append(tick(0, points[0].date.slice(5), "start"), tick(W, points[n - 1].date.slice(5), "end"));
  return h("div", { class: "chart" }, svg);
}

function lineChart(points) {
  const W = 560, H = 120;
  const vals = points.map((p) => p.follower_count);
  const lo = Math.min(...vals), hi = Math.max(...vals), span = Math.max(1, hi - lo);
  const xy = points.map((p, i) => [points.length > 1 ? (i / (points.length - 1)) * W : W / 2, 8 + (1 - (p.follower_count - lo) / span) * (H - 16)]);
  const svg = s("svg", { viewBox: `0 0 ${W} ${H + 16}`, role: "img", "aria-label": `Followers from ${lo} to ${hi}` });
  svg.append(s("line", { class: "axis", x1: 0, x2: W, y1: H + 0.5, y2: H + 0.5 }),
    s("polyline", { class: "line", points: xy.map((p) => p.join(",")).join(" ") }));
  xy.forEach(([x, y], i) => {
    const pt = s("circle", { class: "pt", cx: x, cy: y, r: 4 });
    const hit = s("circle", { class: "hit", cx: x, cy: y, r: 10 });
    hit.addEventListener("mousemove", (e) => showTip(e, `${local(points[i].sampled_at)} · ${points[i].follower_count} followers`));
    hit.addEventListener("mouseleave", hideTip);
    svg.append(pt, hit);
  });
  const tick = (x, text, anchor) => { const t = s("text", { class: "tick", x, y: H + 13, "text-anchor": anchor }); t.textContent = text; return t; };
  svg.append(tick(0, String(local(points[0].sampled_at)).split(",")[0], "start"), tick(W, String(local(points.at(-1).sampled_at)).split(",")[0], "end"));
  return h("div", { class: "chart" }, svg);
}

function hbars(items, { format = (v) => v, max } = {}) {
  if (!items.length) return h("div", { class: "empty" }, "No data yet");
  const top = max ?? Math.max(1, ...items.map((i) => i.value));
  return h("div", {}, items.map((i) => {
    const fill = h("div", { class: "hbar-fill" });
    fill.style.width = `${Math.min(100, (i.value / top) * 100)}%`;
    return h("div", { class: "hbar" }, h("span", { class: "hbar-name", title: i.name }, i.name),
      h("div", { class: "hbar-track", role: "img", "aria-label": `${i.name}: ${format(i.value)}` }, fill), h("span", { class: "hbar-val" }, format(i.value)));
  }));
}

function table(cols, rows, empty = "No records yet") {
  if (!rows.length) return h("div", { class: "empty" }, empty);
  return h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, cols.map(([c, , cls]) => h("th", { class: cls === "num" ? "num" : null }, c)))),
    h("tbody", {}, rows.map((r) => h("tr", {}, cols.map(([, f, cls]) => h("td", { class: cls }, f(r))))))));
}

const FUNNEL_COLS = [["Name", (g) => g.name], ["Total", (g) => g.total, "num"], ["Approved", (g) => g.approved, "num"],
  ["Dropped", (g) => g.dropped, "num"], ["Expired", (g) => g.expired, "num"], ["Open", (g) => g.open, "num"],
  ["Acceptance", (g) => pct(g.acceptance_pct), "num"]];

async function renderReports(el) {
  el.append(emptyCard("Loading reports…"));
  let r;
  try { r = await api("/api/reports"); } catch (e) { el.replaceChildren(emptyCard(e.message)); return; }
  if (state.view !== "reports") return;
  const names = { discovered: "Discovered", drafted: "Drafts queued", dry_runs: "Dry runs", executed: "Executed" };
  const q = r.quality;
  const st = r.strategies;
  const plays = Object.keys({ ...st.engagement, ...st.usage });
  el.replaceChildren();
  el.classList.add("stack");
  el.append(
    h("div", { class: "charts" }, Object.entries(names).map(([k, label]) => h("div", { class: "card chart-card" },
      h("div", { class: "chart-head" }, h("span", { class: "chart-title" }, `${label} · ${r.days} days`),
        h("span", { class: "chart-total" }, r.daily[k].reduce((a, p) => a + p.value, 0))),
      barChart(r.daily[k], label)))),
    h("details", { class: "data-table" }, h("summary", {}, "Daily data table"),
      table([["Date", (d) => d.date], ...Object.entries(names).map(([k, label]) => [label, (d) => d[k], "num"])],
        r.daily.discovered.map((p, i) => ({ date: p.date, ...Object.fromEntries(Object.keys(names).map((k) => [k, r.daily[k][i].value])) })).reverse())),
    h("div", { class: "grid grid-4" },
      kpi("Drafts (30d)", q.drafts, "reviewable drafts created"),
      kpi("Avg critic", num(q.critic_avg), "out of 10, when the critic ran"),
      kpi("Avg rank", num(q.rank_avg, 2), "engagement estimate, weak prior"),
      kpi("Injection flags", q.injection_flags, `${q.linted} drafts with lint flags`)),
    h("div", { class: "grid grid-2" },
      card("Acceptance by lane (30d)", table(FUNNEL_COLS, r.lanes)),
      card("Acceptance by action type (30d)", table(FUNNEL_COLS, r.types))),
    h("div", { class: "grid grid-3" },
      card("Gate failures (30d)", hbars(r.gate_failures.map((f) => ({ name: f.name, value: f.count })))),
      card("Gate decisions (30d)", hbars(r.gate_decisions.map((f) => ({ name: f.name ?? "unknown", value: f.count })))),
      card("Breakers (30d)", r.breakers.length
        ? h("div", { class: "list" }, r.breakers.map((b) => h("div", { class: "list-row" }, h("span", { class: "dot bad" }), h("span", {}, b.name),
            h("span", { class: "qitem-id" }, `${b.count}× · last ${ago(b.last)}`))))
        : h("div", { class: "empty" }, "No breaker trips"))),
    h("div", { class: "grid grid-2" },
      card("Strategy plays (30d)",
        h("div", { class: "hint" }, st.bandit_enabled
          ? (st.policy ? `Adaptive policy active · reply share ${Math.round(st.policy.reply_share * 100)}% · max post age ${st.policy.max_age_minutes} min`
            : "Bandit enabled, waiting for enough mature outcomes.")
          : "Bandit off (growth.bandit_enabled). Engagement rates are informational."),
        table([["Play", (p) => p], ["Queued", (p) => st.usage[p] ?? 0, "num"],
          ["Engaged", (p) => (p in st.engagement ? `${Math.round(st.engagement[p] * 100)}%` : "n/a"), "num"]], plays, "No plays recorded yet")),
      card("Lint flags (30d)", hbars(r.lint_flags.map((f) => ({ name: f.name, value: f.count }))))),
    h("div", { class: "grid grid-2" },
      card("Top performers (24h samples)", r.top.length
        ? h("div", { class: "list" }, r.top.map((t) => h("div", { class: "list-row" }, chip(t.action_type, "accent"),
            h("span", { class: "qitem-text" }, t.content), h("strong", { class: "qitem-id" }, `${t.engagement} eng.`))))
        : h("div", { class: "empty" }, "No measured outcomes yet")),
      card("Audience pipeline",
        kv([["Candidates", r.audience.candidates], ["Warmed up", r.audience.warmed], ["Followed", r.audience.followed],
          ["Followed back", r.audience.followed_back], ["Average fit", num(r.audience.fit_avg, 2)]]),
        h("div", { class: "section-label" }, "Primary followers"),
        r.followers.length > 1 ? lineChart(r.followers) : h("div", { class: "empty" }, "Needs two or more follower samples (discovery.primary_handle)"))),
  );
}

// ---- activity ----
function csv(rows) {
  const keys = Object.keys(rows[0] || {});
  const cell = (v) => `"${String(v !== null && typeof v === "object" ? JSON.stringify(v) : v ?? "").replace(/"/g, '""')}"`;
  return [keys.map(cell).join(","), ...rows.map((r) => keys.map((k) => cell(r[k])).join(","))].join("\n");
}

// ---- activity: compact rows that expand in place ----
const compact = (v) => {
  if (v === null || v === undefined || v === "") return "—";
  const n = Number(v), a = Math.abs(n);
  if (a >= 1e6) return `${(n / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
  if (a >= 1e4) return `${Math.round(n / 1e3)}K`;
  if (a >= 1e3) return `${(n / 1e3).toFixed(1).replace(/\.0$/, "")}K`;
  return String(n);
};
const xPost = (id) => `https://x.com/i/status/${encodeURIComponent(id)}`;
const xUser = (handle) => `https://x.com/${encodeURIComponent(handle)}`;
const xUid = (id) => `https://x.com/i/user/${encodeURIComponent(id)}`;
const extLink = (href, label) => h("a", { class: "chip accent", href, target: "_blank", rel: "noopener noreferrer" }, `${label} ↗`);
const when = (v) => h("span", { class: "nowrap", title: local(v) }, ago(v));
function chevron() {
  const svg = s("svg", { viewBox: "0 0 12 12", "aria-hidden": "true" });
  svg.append(s("path", { d: "M4.5 2.5L8 6l-3.5 3.5" }));
  return svg;
}
const LONG_FIELDS = new Set(["content", "text", "author_bio", "top_replies", "result"]);
const labelize = (k) => k.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
function fmtField(k, v) {
  if (/(_at|_for)$/.test(k)) return `${local(v)} · ${ago(v)}`;
  if (/_flag$/.test(k)) return v ? "Yes" : "No";
  if (typeof v === "number" && !Number.isInteger(v)) return String(+v.toFixed(3));
  if (typeof v === "string" && v.startsWith("[")) {
    try { const a = JSON.parse(v); if (Array.isArray(a)) return a.length ? a.join(", ") : "None"; } catch { /* plain text */ }
  }
  return typeof v === "object" ? JSON.stringify(v) : String(v);
}
function prettyJSON(v) { try { return JSON.stringify(JSON.parse(v), null, 2); } catch { return v; } }

const ACTIVITY = {
  decided: { label: "Decisions", key: (r) => r.id, text: (r) => r.content,
    cols: [["#", (r) => h("span", { class: "mono" }, r.id)], ["Type", (r) => chip(r.action_type, "accent")], ["Status", (r) => chip(r.status, STATUS_KIND[r.status])],
      ["Source", (r) => r.source || "—"], ["Content", (r) => r.content || r.target_tweet_id || r.target_user_id || "—", "clip"], ["Created", (r) => when(r.created_at)]],
    links: (r) => [r.executed_tweet_id && extLink(xPost(r.executed_tweet_id), "Posted"), r.target_tweet_id && extLink(xPost(r.target_tweet_id), "Target post"),
      r.target_user_id && extLink(xUid(r.target_user_id), "Target account")] },
  ledger: { label: "Ledger", key: (r) => r.id, text: () => null,
    cols: [["#", (r) => h("span", { class: "mono" }, r.id)], ["Type", (r) => chip(r.action_type, "accent")], ["Target", (r) => r.target_tweet_id || r.target_user_id || "—", "clip"],
      ["Account", (r) => r.account || "—"], ["When", (r) => when(r.executed_at)]],
    links: (r) => [r.executed_tweet_id && extLink(xPost(r.executed_tweet_id), "Result"), r.target_tweet_id && extLink(xPost(r.target_tweet_id), "Target post")] },
  audit: { label: "Audit log", key: (r) => r.id, text: (r) => (r.result ? prettyJSON(r.result) : null), mono: true,
    cols: [["#", (r) => h("span", { class: "mono" }, r.id)], ["Kind", (r) => chip(r.kind, r.kind === "breaker" ? "bad" : "")], ["Result", (r) => r.result || "—", "clip"],
      ["When", (r) => when(r.sampled_at)]],
    links: (r) => [r.tweet_id && extLink(xPost(r.tweet_id), "Post")] },
  discovered: { label: "Discovered", key: (r) => r.tweet_id, text: (r) => r.text, untrusted: true,
    cols: [["Author", (r) => h("strong", {}, `@${r.author_handle || "?"}`)], ["Followers", (r) => compact(r.author_follower_count), "num"],
      ["Post", (r) => (r.text || "").replace(/\s+/g, " "), "clip"], ["Velocity", (r) => num(r.velocity, 2), "num"], ["Posted", (r) => when(r.posted_at)]],
    extra: (r) => [r.author_bio ? h("div", { class: "reply" }, h("strong", {}, "Bio "), r.author_bio) : null,
      r.top_replies?.length ? h("div", { class: "replies" }, h("div", { class: "section-label" }, `Top replies (${r.top_replies.length})`),
        r.top_replies.map((p) => h("div", { class: "reply" }, h("strong", {}, `@${p.handle || "?"} `), p.text || ""))) : null],
    links: (r) => [extLink(xPost(r.tweet_id), "Open post"), r.author_handle && extLink(xUser(r.author_handle), `@${r.author_handle}`)] },
  outcomes: { label: "Outcomes", key: (r) => `${r.executed_tweet_id}:${r.sample_stage}:${r.sampled_at}`, text: (r) => r.content,
    cols: [["Type", (r) => chip(r.action_type || "?", "accent")], ["Stage", (r) => r.sample_stage], ["Likes", (r) => compact(r.likes), "num"],
      ["Replies", (r) => compact(r.replies), "num"], ["Reposts", (r) => compact(r.reposts), "num"], ["Content", (r) => r.content || "—", "clip"], ["Sampled", (r) => when(r.sampled_at)]],
    links: (r) => [r.executed_tweet_id && extLink(xPost(r.executed_tweet_id), "Post")] },
  candidates: { label: "Candidates", key: (r) => r.user_id, text: () => null,
    cols: [["Handle", (r) => h("strong", {}, `@${r.handle || "?"}`)], ["Followers", (r) => compact(r.follower_count), "num"], ["F/F", (r) => num(r.ff_ratio, 2), "num"],
      ["Fit", (r) => num(r.fit_score, 2), "num"], ["Warm-up", (r) => chip(r.warmup_status || "none", r.warmup_status && r.warmup_status !== "none" ? "accent" : "")],
      ["Followed", (r) => (r.followed_at ? when(r.followed_at) : "—")], ["Back", (r) => (r.followed_back == null ? "—" : r.followed_back ? chip("yes", "ok") : "no")],
      ["Last seen", (r) => when(r.last_posted_at)]],
    links: (r) => [r.handle && extLink(xUser(r.handle), "Profile")] },
};

function detailBody(spec, r) {
  const text = spec.text(r);
  const fields = Object.entries(r).filter(([k, v]) => v !== null && v !== "" && !LONG_FIELDS.has(k) && !(Array.isArray(v) && !v.length));
  return h("div", {},
    spec.untrusted ? chip("Untrusted source text", "warn") : null,
    text ? h("div", { class: `detail-text ${spec.mono ? "mono" : ""}` }, text) : null,
    spec.extra ? spec.extra(r) : null,
    h("dl", { class: "detail-grid" }, fields.flatMap(([k, v]) => [h("div", {}, h("dt", {}, labelize(k)), h("dd", {}, fmtField(k, v)))])),
    h("div", { class: "detail-links" }, spec.links(r).filter(Boolean)));
}

function rowsTable(tab, spec, rows) {
  const tbody = h("tbody");
  for (const r of rows) {
    const id = `${tab}:${spec.key(r)}`;
    const open = state.expanded.has(id);
    const toggle = h("button", { class: "rowtoggle", "aria-expanded": String(open), "aria-label": "Show details" }, chevron());
    const main = h("tr", { class: `main ${open ? "open" : ""}` }, h("td", { class: "chev" }, toggle),
      spec.cols.map(([, f, cls]) => h("td", { class: cls }, f(r))));
    const cell = h("td", { colspan: spec.cols.length + 1 }, open ? detailBody(spec, r) : null);
    const detail = h("tr", { class: "detail", hidden: !open }, cell);
    const flip = () => {
      const now = !state.expanded.has(id);
      if (now) state.expanded.add(id); else state.expanded.delete(id);
      main.classList.toggle("open", now);
      detail.hidden = !now;
      toggle.setAttribute("aria-expanded", String(now));
      if (now && !cell.firstChild) cell.append(detailBody(spec, r));
    };
    main.addEventListener("click", (e) => {
      if (e.target.closest("a, button") || String(window.getSelection())) return;
      flip();
    });
    toggle.addEventListener("click", flip);
    tbody.append(main, detail);
  }
  return h("div", { class: "table-wrap rows" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", { class: "chev" }, h("span", { class: "faint" }, "")),
      spec.cols.map(([c, , cls]) => h("th", { class: cls === "num" ? "num" : null }, c)))), tbody));
}

function searchBox(placeholder, value, onInput) {
  const input = h("input", { type: "search", placeholder, value, "aria-label": placeholder });
  input.addEventListener("input", () => onInput(input.value));
  const glass = s("svg", { viewBox: "0 0 16 16", "aria-hidden": "true", fill: "none", stroke: "currentColor", "stroke-width": "1.8", "stroke-linecap": "round" });
  glass.append(s("circle", { cx: "7", cy: "7", r: "4.6" }), s("path", { d: "M10.5 10.5L14 14" }));
  return h("div", { class: "search" }, glass, input);
}

async function renderActivity(el) {
  const exportBtn = h("button", { class: "btn btn-small", disabled: true }, "Export CSV");
  const collapse = h("button", { class: "btn btn-small" }, "Collapse all");
  const holder = h("div", {}, emptyCard("Loading…"));
  const foot = h("div", { class: "table-foot" });
  let rows = [];
  const draw = () => {
    const q = state.activityQuery.trim().toLowerCase();
    const shown = q ? rows.filter((r) => JSON.stringify(r).toLowerCase().includes(q)) : rows;
    const spec = ACTIVITY[state.activityTab];
    holder.replaceChildren(shown.length ? rowsTable(state.activityTab, spec, shown) : emptyCard(q ? "No rows match the search" : "No records yet"));
    foot.textContent = rows.length ? `Showing ${shown.length} of ${rows.length} · newest first · click a row for details` : "";
  };
  collapse.addEventListener("click", () => { state.expanded.clear(); draw(); });
  el.append(h("div", { class: "toolbar" },
    h("div", { class: "tabs" }, Object.entries(ACTIVITY).map(([k, spec]) =>
      h("button", { class: `tab ${state.activityTab === k ? "active" : ""}`, onclick: () => { state.activityTab = k; render(); } }, spec.label))),
    h("span", { class: "spacer" }), searchBox("Search rows", state.activityQuery, (v) => { state.activityQuery = v; draw(); }), collapse, exportBtn),
    holder, foot);
  let data;
  try { data = await api("/api/activity"); } catch (e) { holder.replaceChildren(emptyCard(e.message)); return; }
  if (state.view !== "activity") return;
  rows = data[state.activityTab] || [];
  exportBtn.disabled = !rows.length;
  exportBtn.addEventListener("click", () => {
    const a = h("a", { download: `twix-${state.activityTab}-${new Date().toISOString().slice(0, 10)}.csv` });
    a.href = URL.createObjectURL(new Blob([csv(rows)], { type: "text/csv" }));
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });
  draw();
}

// ---- compose ----
let formSeq = 0;
function form(title, hint, fields, submit, label = "Submit") {
  const inputs = {};
  const body = fields.map(([key, lbl, type, extra = {}]) => {
    const id = `f${++formSeq}`;
    const input = type === "textarea" ? h("textarea", { class: "input", id, ...extra })
      : type === "select" ? h("select", { class: "select input", id }, extra.options.map((o) => h("option", { value: o }, o)))
      : h("input", { class: "input", id, type, ...extra });
    inputs[key] = input;
    return h("div", { class: "field" }, h("label", { for: id }, lbl), input);
  });
  const button = h("button", { class: "btn btn-primary" }, label);
  button.addEventListener("click", async () => {
    button.disabled = true;
    const values = Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value.trim()]));
    const res = await submit(values);
    button.disabled = false;
    if (res) {
      Object.values(inputs).forEach((i) => { if (i.tagName !== "SELECT") i.value = ""; });
      if (res.id && title !== "Engage") { state.selected = res.id; state.scope = "open"; }
    }
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, title), hint ? h("div", { class: "hint" }, hint) : null, body, button);
}

function mediaForm() {
  const file = h("input", { type: "file", accept: "image/jpeg,image/png,image/gif,image/webp", id: "media-file", class: "input" });
  const preview = h("div", { class: "file-pick" }, "No image selected");
  const caption = h("textarea", { class: "input", id: "media-caption", maxlength: "280" });
  const button = h("button", { class: "btn btn-primary" }, "Queue media post");
  file.addEventListener("change", () => {
    preview.replaceChildren(file.files[0] ? `${file.files[0].name} · ${(file.files[0].size / 1024).toFixed(0)} KB` : "No image selected");
    if (file.files[0]) {
      const img = h("img", { alt: "Selected image preview" });
      img.src = URL.createObjectURL(file.files[0]);
      preview.append(img);
    }
  });
  button.addEventListener("click", async () => {
    const f = file.files[0];
    if (!f) return toast("Choose an image", "bad");
    if (f.size > 5 * 1024 * 1024) return toast("Images are limited to 5 MB", "bad");
    button.disabled = true;
    const data = await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1]);
      reader.readAsDataURL(f);
    });
    const res = await act("/api/compose/media", { caption: caption.value.trim(), data });
    button.disabled = false;
    if (res) { file.value = ""; caption.value = ""; preview.replaceChildren("No image selected"); }
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, "Media post"),
    h("div", { class: "hint" }, "Same as forwarding an image to the bot. Live media posting needs a verified adapter; until then it dry-runs."),
    h("div", { class: "field" }, h("label", { for: "media-file" }, "Image (JPEG, PNG, GIF, WebP · up to 5 MB)"), file), preview,
    h("div", { class: "field" }, h("label", { for: "media-caption" }, "Caption (1–280 characters, no links)"), caption), button);
}

function renderCompose(el) {
  el.append(h("div", { class: "grid grid-2" },
    form("Original post", "Queued as Tier 3 for review. Leave the time empty for the evergreen buffer.",
      [["text", "Text", "textarea", { maxlength: "4000" }], ["scheduled_for", "Schedule (ISO time with offset, optional)", "text", { placeholder: "2026-12-06T14:00:00Z" }]],
      (v) => act("/api/compose/post", v), "Queue post"),
    mediaForm(),
    form("Sourced original", "Drafts in post voice from public material. Numbers must appear verbatim in the excerpt.",
      [["url", "HTTPS source URL", "url"], ["excerpt", "Public excerpt (up to 3500 characters)", "textarea", { maxlength: "3500" }]],
      (v) => act("/api/compose/draft_public", v), "Draft original"),
    form("Draft from topic", "Uses llm.local_ideation_model, or the configured provider when it is null.",
      [["topic", "Topic or seed", "text", { maxlength: "500" }]], (v) => act("/api/compose/draft", v), "Draft"),
    form("Reply help", "Needs content.reply_help_enabled and a fresh discovered post.",
      [["tweet_id", "Post ID", "text", { inputmode: "numeric" }]], (v) => act("/api/compose/reply_help", v), "Draft reply"),
    form("Engage", "Likes and bookmarks are Tier 1; follows and unfollows go to review.",
      [["kind", "Action", "select", { options: ["like", "bookmark", "follow", "unfollow"] }],
        ["target", "Post ID (like, bookmark) or user ID (follow, unfollow)", "text", { inputmode: "numeric" }]],
      (v) => act(`/api/compose/${v.kind}`, { target: v.target }), "Queue"),
    form("Warm-up response", "Record that a warmed-up account liked or replied back (Telegram /response).",
      [["user_id", "User ID", "text", { inputmode: "numeric" }], ["response_kind", "Response", "select", { options: ["like", "reply"] }],
        ["evidence_id", "Evidence post ID", "text", { inputmode: "numeric" }]],
      (v) => act("/api/compose/response", v), "Record"),
    privateReplyForm(),
    form("Reconcile", "Record whether an uncertain action actually posted, then resume.",
      [["id", "Queue item ID", "text", { inputmode: "numeric" }], ["outcome", "Outcome", "select", { options: ["sent", "unsent"] }],
        ["tweet_id", "Posted ID (sent only, optional)", "text", { inputmode: "numeric" }]],
      (v) => act("/api/control/reconcile", { id: Number(v.id), outcome: v.outcome, tweet_id: v.tweet_id || null }), "Record"),
  ));
}

function privateReplyForm() {
  const goal = h("input", { class: "input", id: "pr-goal", maxlength: "500", autocomplete: "off" });
  const excerpt = h("textarea", { class: "input", id: "pr-excerpt", maxlength: "3500", autocomplete: "off" });
  const hosted = h("input", { type: "checkbox", id: "pr-hosted", class: "switch" });
  hosted.checked = !!state.overview?.llm?.private_replies_hosted;
  const out = h("div", { class: "result", hidden: true });
  const button = h("button", { class: "btn btn-primary" }, "Preview reply");
  button.addEventListener("click", async () => {
    out.hidden = true;
    button.disabled = true;
    const res = await act("/api/private_reply", { goal: goal.value.trim(), excerpt: excerpt.value.trim(), hosted: hosted.checked }, { quiet: true });
    button.disabled = false;
    if (!res) return;
    const copy = h("button", { class: "btn btn-small" }, "Copy");
    copy.addEventListener("click", () => navigator.clipboard.writeText(res.text || "").then(() => toast("Copied")));
    out.replaceChildren(h("div", { class: "result-head" }, chip(res.decision, res.decision === "draft" ? "ok" : "warn"), h("span", { class: "faint" }, `via ${res.provider || "?"}`), res.text ? copy : null),
      res.text ? h("div", { class: "result-text" }, res.text) : null, h("div", { class: "hint" }, res.rationale));
    out.hidden = false;
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, "Private reply"),
    h("div", { class: "hint" }, "Preview only. The excerpt and reply are never queued, logged or stored. Send the final message yourself."),
    h("div", { class: "field" }, h("label", { for: "pr-goal" }, "Goal (up to 500 characters)"), goal),
    h("div", { class: "field" }, h("label", { for: "pr-excerpt" }, "Inbound excerpt (up to 3500 characters)"), excerpt),
    h("label", { class: "toggle-row", for: "pr-hosted" }, hosted, h("span", {}, "Use the configured provider instead of local Ollama")),
    button, out);
}

// ---- health / runs ----
function jobCard(j) {
  const kind = j.running ? "accent" : j.exit_code === 0 ? "ok" : j.exit_code == null ? "" : "bad";
  const label = j.running ? "Running" : j.exit_code == null ? "Idle" : j.exit_code === 0 ? "Done" : `Exit ${j.exit_code}`;
  const run = h("button", { class: "btn btn-small btn-primary", disabled: j.running }, "Run");
  run.addEventListener("click", async () => { await act(`/api/jobs/${j.name}`, {}); pollJobs(); });
  const stop = h("button", { class: "btn btn-small", disabled: !j.running }, "Stop");
  stop.addEventListener("click", async () => { await act(`/api/jobs/${j.name}/stop`, {}); pollJobs(); });
  const last = j.output.at(-1);
  const log = h("details", { open: state.openLogs.has(j.name) },
    h("summary", {}, `Output (${j.output.length} line${j.output.length === 1 ? "" : "s"})`),
    h("pre", { class: "log" }, j.output.slice(-80).join("\n")));
  log.addEventListener("toggle", () => { if (log.open) state.openLogs.add(j.name); else state.openLogs.delete(j.name); });
  return h("div", { class: "job" },
    h("div", { class: "job-head" }, h("strong", {}, j.label), chip(label, kind),
      h("span", { class: "faint" }, j.started_at ? `started ${ago(j.started_at)}${j.finished_at ? ` · finished ${ago(j.finished_at)}` : ""}` : "Not run yet"),
      h("span", { class: "spacer" }), run, stop),
    last ? h("div", { class: "job-last", title: last }, last) : null,
    j.output.length ? log : null);
}

let jobTimer = null;
async function pollJobs() {
  clearTimeout(jobTimer);
  const holder = $("jobs");
  if (!holder || state.view !== "health") return;
  try {
    const list = await api("/api/jobs");
    holder.replaceChildren(...list.map(jobCard));
    holder.querySelectorAll("pre.log").forEach((p) => { p.scrollTop = p.scrollHeight; });
    if (list.some((j) => j.running)) jobTimer = setTimeout(pollJobs, 2000);
  } catch (e) {
    holder.replaceChildren(h("div", { class: "empty" }, e.message));
  }
}

function burnerForm() {
  const user = h("input", { class: "input", id: "burner-user", autocomplete: "off", placeholder: "handle without @" });
  const auth = h("input", { class: "input", id: "burner-auth", type: "password", autocomplete: "off" });
  const ct0 = h("input", { class: "input", id: "burner-ct0", type: "password", autocomplete: "off" });
  const button = h("button", { class: "btn btn-primary" }, "Save session");
  button.addEventListener("click", async () => {
    button.disabled = true;
    const res = await act("/api/burner", { username: user.value.trim(), auth_token: auth.value, ct0: ct0.value });
    button.disabled = false;
    auth.value = ""; ct0.value = "";  // never keep cookie values on screen
    if (res) user.value = "";
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, "Discovery session"),
    h("div", { class: "hint" }, "Burner (read-only) account. In its browser profile open x.com, then DevTools → Application → Cookies → https://x.com. Saving the same handle replaces its session. Values are stored in data/accounts.db and never shown again."),
    h("div", { class: "field" }, h("label", { for: "burner-user" }, "Burner handle"), user),
    h("div", { class: "grid grid-2 tight" },
      h("div", { class: "field" }, h("label", { for: "burner-auth" }, "auth_token"), auth),
      h("div", { class: "field" }, h("label", { for: "burner-ct0" }, "ct0"), ct0)),
    button);
}

async function renderHealth(el) {
  const run = h("button", { class: "btn btn-small btn-primary" }, "Run checks");
  const box = h("div", {}, h("div", { class: "empty" }, "Probes contact 9Router, Ollama and the burner pool. Run them on demand."));
  const title = h("span", { class: "subtle" });
  run.addEventListener("click", async () => {
    run.disabled = true;
    box.replaceChildren(h("div", { class: "empty" }, "Checking…"));
    try {
      const results = await api("/api/health");
      const failing = results.filter((r) => r.ok === false).length;
      title.textContent = `${failing ? `${failing} failing` : "All passing"} · ${new Date().toLocaleTimeString()}`;
      box.replaceChildren(h("div", {}, results.map((r) =>
        h("div", { class: "probe" }, h("span", { class: `dot ${r.ok === true ? "ok" : r.ok === false ? "bad" : ""}`, role: "img", "aria-label": r.ok === true ? "OK" : r.ok === false ? "Failing" : "Info" }),
          h("strong", {}, r.name), h("span", {}, r.detail)))));
    } catch (e) {
      box.replaceChildren(h("div", { class: "empty" }, e.message));
    }
    run.disabled = false;
  });
  el.classList.add("stack");
  el.append(
    h("div", { class: "card" }, h("div", { class: "card-title" }, h("span", {}, "Health probes"), h("span", { class: "row-end" }, title, run)), box),
    h("div", { class: "grid grid-2" },
      h("div", { class: "card" }, h("div", { class: "card-title" }, "Run now"),
        h("div", { class: "hint" }, "One-shot worker and auditor runs with the saved settings. Neither posts to X; approved items still wait for the scheduler."),
        h("div", { id: "jobs", class: "jobs" }, h("div", { class: "empty" }, "Loading…"))),
      burnerForm()));
  pollJobs();
}

// ---- settings: section list on the left, inset grouped rows on the right ----
const fmtSetting = (v) => (v === null || v === undefined ? "not set" : Array.isArray(v) ? (v.length ? v.join(", ") : "none") : typeof v === "boolean" ? (v ? "On" : "Off") : String(v));
let setSeq = 0;

function tokenInput(id, values, handles, onChange) {
  const items = [...(values || [])];
  const input = h("input", { id, placeholder: handles ? "Add a handle and press Enter" : "Add a query and press Enter", autocomplete: "off" });
  const box = h("div", { class: "tokens" });
  const clean = (v) => (handles ? v.trim().replace(/^@/, "") : v.trim());
  const draw = () => box.replaceChildren(...items.map((t, i) => h("span", { class: "token" }, handles ? `@${t}` : t,
    h("button", { type: "button", "aria-label": `Remove ${t}`, onclick: () => { items.splice(i, 1); draw(); onChange(); input.focus(); } }, "×"))), input);
  input.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || (handles && e.key === ",")) && clean(input.value)) {
      e.preventDefault();
      if (!items.includes(clean(input.value))) items.push(clean(input.value));
      input.value = "";
      draw(); onChange(); input.focus();
    } else if (e.key === "Backspace" && !input.value && items.length) {
      items.pop(); draw(); onChange(); input.focus();
    }
  });
  input.addEventListener("input", onChange);
  box.addEventListener("click", (e) => { if (e.target === box) input.focus(); });
  draw();
  return [box, () => [...items, ...(clean(input.value) ? [clean(input.value)] : [])], id];
}

// Returns [element, read(), focusable id, wide?]
function settingControl(f, onChange) {
  const id = `set-${++setSeq}`;
  const v = f.value;
  const watch = (el) => { el.addEventListener("input", onChange); el.addEventListener("change", onChange); return el; };
  const toNum = (x) => (x.trim() === "" ? null : Number(x));
  const numAttrs = { type: "number", step: f.kind === "float" || f.kind === "float_pair" ? "any" : "1", min: f.bounds?.[0], max: f.bounds?.[1], class: "input num-input" };
  if (f.kind === "bool") {
    const i = watch(h("input", { type: "checkbox", class: "switch", id, role: "switch" }));
    i.checked = !!v;
    return [i, () => i.checked, id];
  }
  if (f.kind === "choice") {
    const i = watch(h("select", { class: "select input", id }, f.bounds.map((o) => h("option", { value: o }, o))));
    i.value = v;
    return [i, () => i.value, id];
  }
  if (f.kind === "int" || f.kind === "float") {
    const i = watch(h("input", { ...numAttrs, id, value: v ?? "" }));
    return [i, () => toNum(i.value), id];
  }
  if (["int_pair", "float_pair", "ratio"].includes(f.kind)) {
    const a = watch(h("input", { ...numAttrs, id, value: v?.[0] ?? "", "aria-label": `${f.label}, first value` }));
    const b = watch(h("input", { ...numAttrs, value: v?.[1] ?? "", "aria-label": `${f.label}, second value` }));
    return [h("span", { class: "pair" }, a, h("span", { class: "faint" }, f.kind === "ratio" ? ":" : "–"), b), () => [toNum(a.value), toNum(b.value)], id];
  }
  if (f.kind === "terms" || f.kind === "handles") return [...tokenInput(id, v, f.kind === "handles", onChange), true];
  const i = watch(h("input", { class: "input", id, value: v ?? "", placeholder: f.kind.endsWith("?") ? "Not set" : "", autocomplete: "off", spellcheck: "false" }));
  return [i, () => (f.kind.endsWith("?") && !i.value.trim() ? null : i.value.trim()), id];
}

async function resetSettings(paths) {
  if (state.draftDirty && !confirm("Reset and discard your other unsaved changes?")) return;
  if (await act("/api/settings", { reset: paths })) { state.draftDirty = false; render(); }
}

function settingRow(f, readers, onChange) {
  const [control, read, id, wide] = settingControl(f, onChange);
  readers.push([f, read]);
  const reset = f.overridden ? h("button", { class: "linkbtn", onclick: () => resetSettings([f.path]) }, "Reset") : null;
  const help = [f.help, f.overridden ? `Default ${fmtSetting(f.default)}` : null].filter(Boolean).join(" · ");
  return h("div", { class: `srow ${wide ? "wide" : ""}`, "data-search": `${f.label} ${f.help || ""} ${f.path}`.toLowerCase() },
    h("div", { class: "srow-label" }, f.overridden ? h("span", { class: "custom-dot", title: "Changed from the default" }) : null, h("label", { for: id }, f.label)),
    help || reset ? h("div", { class: "srow-help" }, help, reset ? " · " : null, reset) : null,
    h("div", { class: "srow-control" }, control));
}

function budgetMatrix(fields, readers, onChange) {
  const byMode = { active: {}, away: {} };
  for (const f of fields) { const [, mode, key] = f.path.split("."); byMode[mode][key] = f; }
  const grid = h("div", { class: "matrix" }, h("div", { class: "mh" }, "Ceiling"), h("div", { class: "mh mc" }, "Active"), h("div", { class: "mh mc" }, "Away"));
  for (const [key, af] of Object.entries(byMode.active)) {
    const pair = [af, byMode.away[key]].filter(Boolean);
    const custom = pair.filter((f) => f.overridden);
    grid.append(h("div", {}, h("div", {},
      h("div", { class: "srow-label" }, custom.length ? h("span", { class: "custom-dot", title: "Changed from the default" }) : null, af.label),
      h("div", { class: "srow-help" }, af.help || "", custom.length ? h("span", {}, af.help ? " · " : "", h("button", { class: "linkbtn", onclick: () => resetSettings(custom.map((f) => f.path)) }, "Reset")) : null))));
    for (const f of pair) {
      const [control, read] = settingControl(f, onChange);
      readers.push([f, read]);
      control.querySelectorAll?.("input").forEach((i) => i.setAttribute("aria-label", `${af.label}, ${f.path.split(".")[1]}`));
      if (control.tagName === "INPUT") control.setAttribute("aria-label", `${af.label}, ${f.path.split(".")[1]}`);
      grid.append(h("div", { class: "mc" }, control));
    }
  }
  return h("div", { class: "group" }, grid);
}

async function renderSettings(el) {
  let data;
  try { data = await api("/api/settings"); } catch (e) { return el.append(emptyCard(e.message)); }
  if (state.view !== "settings") return;
  const readers = [];
  const sections = [...data.groups.map((g) => ({ ...g, locked: false })),
    { name: "Safety", description: "Switches that change only in config/settings.yaml, on an explicit decision. Secrets live in .env and never appear here.", fields: [], locked: true }];
  if (!sections.some((g) => g.name === state.settingsSection)) state.settingsSection = sections[0].name;

  const counter = h("span", { class: "dirty" });
  const save = h("button", { class: "btn btn-primary btn-small" }, "Save");
  const discard = h("button", { class: "btn btn-small" }, "Discard");
  const bar = h("div", { class: "savebar", hidden: true }, counter, h("span", { class: "faint" }, `→ ${data.file}`), discard, save);
  const changes = () => Object.fromEntries(readers.filter(([f, read]) => JSON.stringify(read()) !== JSON.stringify(f.value)).map(([f, read]) => [f.path, read()]));
  const navItems = {};
  const update = () => {
    const ch = changes();
    const n = Object.keys(ch).length;
    state.draftDirty = n > 0;
    bar.hidden = !n;
    counter.textContent = `${n} unsaved change${n === 1 ? "" : "s"}`;
    for (const g of sections) navItems[g.name].dot.hidden = !g.fields.some((f) => f.path in ch);
  };
  save.addEventListener("click", async () => { if (await act("/api/settings", { set: changes() })) { state.draftDirty = false; render(); } });
  discard.addEventListener("click", () => { state.draftDirty = false; render(); });

  const blocks = sections.map((g) => {
    let body;
    if (g.locked) {
      body = h("div", { class: "group" }, data.locked.map((l) => h("div", { class: "srow", "data-search": `${l.path} ${l.note}`.toLowerCase() },
        h("div", { class: "srow-label" }, h("span", { class: "mono" }, l.path)), h("div", { class: "srow-help" }, l.note),
        h("div", { class: "srow-control" }, h("span", { class: "locked-val" }, fmtSetting(l.value)), chip("Locked")))));
    } else if (g.name === "Budgets") {
      body = budgetMatrix(g.fields, readers, update);
    } else {
      body = h("div", { class: "group" }, g.fields.map((f) => settingRow(f, readers, update)));
    }
    return h("section", { class: "sec-block", "data-name": g.name, "data-search": `${g.name} ${g.fields.map((f) => f.label).join(" ")}`.toLowerCase() },
      h("h2", { class: "sec-title" }, g.name), h("p", { class: "sec-desc" }, g.description), body);
  });

  const applyFilter = () => {
    const q = state.settingsQuery?.trim().toLowerCase() || "";
    for (const b of blocks) {
      if (!q) { b.hidden = b.dataset.name !== state.settingsSection; b.querySelectorAll(".srow").forEach((r) => { r.hidden = false; }); continue; }
      let any = b.dataset.search.includes(q) && b.dataset.name === "Budgets";
      b.querySelectorAll(".srow").forEach((r) => { r.hidden = !r.dataset.search.includes(q); any ||= !r.hidden; });
      b.hidden = !any;
    }
    for (const [name, item] of Object.entries(navItems)) item.el.classList.toggle("active", !q && name === state.settingsSection);
  };

  const nav = h("div", { class: "card sec-nav" },
    searchBox("Search settings", state.settingsQuery || "", (v) => { state.settingsQuery = v; applyFilter(); }),
    sections.map((g) => {
      const dot = h("span", { class: "dirty-dot", hidden: true, title: "Unsaved changes" });
      const custom = g.locked ? null : g.fields.filter((f) => f.overridden).length;
      const item = h("button", { class: "sec-item" }, g.name, dot, custom ? h("span", { class: "sec-count", title: "Changed from defaults" }, `${custom} custom`) : null);
      item.addEventListener("click", () => { state.settingsSection = g.name; state.settingsQuery = ""; nav.querySelector("input").value = ""; applyFilter(); window.scrollTo({ top: 0 }); });
      navItems[g.name] = { el: item, dot };
      return item;
    }));
  el.append(h("div", { class: "settings" }, nav, h("div", {}, blocks)), bar);
  applyFilter();
}

// ---- ask: plain-words commands ----
const PLAN_KIND = { PROPOSED: "accent", RUNNING: "warn", DONE: "ok", PARTIAL: "warn", FAILED: "bad", INTERRUPTED: "bad",
  REFUSED: "bad", CLARIFY: "accent", CANCELLED: "", EXPIRED: "" };
const RISK = { read: ["read-only", "ok"], change: ["change", "accent"], high: ["high impact", "bad"] };
const ASK_EXAMPLES = ["What's the status?", "Show the open queue", "Hold everything older than an hour",
  "Queue a post about prefix caching for 9am tomorrow", "Switch to away mode"];

// Plans that ended badly raise a toast once, and a desktop alert when alerts are on.
function alertPlans(plans) {
  const bad = plans.filter((p) => ["FAILED", "PARTIAL", "INTERRUPTED"].includes(p.status));
  const first = state.askBad === null;
  state.askBad ??= new Set();
  for (const p of bad) {
    if (state.askBad.has(p.id)) continue;
    state.askBad.add(p.id);
    if (first) continue;
    const text = `Plan #${p.id} ${p.status.toLowerCase()}. Check each step before retrying.`;
    toast(text, "bad");
    if (state.alerts && "Notification" in window && Notification.permission === "granted") new Notification("TwiX assistant", { body: text, tag: `plan-${p.id}` });
  }
}

async function loadAsk() {
  try {
    state.ask = await api("/api/assistant");
    alertPlans(state.ask.plans);
  } catch (e) {
    state.ask = state.ask || { enabled: false, plans: [], error: e.message };
    state.ask.error = e.message;
  }
}

async function askRun(path, body, busyText, btn) {
  if (state.pendingActions) return null;
  state.pendingActions++;
  document.body.classList.add("busy");
  const label = btn?.textContent;
  if (btn) { btn.disabled = true; btn.textContent = busyText; }
  try {
    return await api(path, body);
  } catch (e) {
    toast(e.message, "bad");
    return null;
  } finally {
    state.pendingActions--;
    document.body.classList.toggle("busy", state.pendingActions > 0);
    if (btn) { btn.disabled = false; btn.textContent = label; }
    await loadAsk();
    if (state.view === "ask") render();
    refresh();
  }
}

function planSteps(p) {
  if (!p.steps.length) return null;
  return h("ol", { class: "plan-steps" }, p.steps.map((st, i) => {
    const res = p.results[i];
    const [riskText, riskKind] = RISK[st.risk] || [st.risk, ""];
    const args = Object.entries(st.args).map(([k, v]) => `${k}: ${v}`).join(" · ");
    return h("li", { class: `plan-step ${res ? (res.ok ? "done" : "failed") : ""}` },
      h("div", { class: "plan-step-head" }, h("strong", { class: "mono" }, st.command), chip(riskText, riskKind),
        res ? chip(res.ok ? "done" : "failed", res.ok ? "ok" : "bad") : null),
      args ? h("div", { class: "plan-args" }, args) : null,
      st.why ? h("div", { class: "faint" }, st.why) : null,
      res ? h("pre", { class: "plan-result" }, res.message) : null);
  }));
}

function planAlerts(p) {
  if (!p.alerts.length) return null;
  return h("div", { class: "notices" }, p.alerts.map((a) =>
    h("div", { class: `notice ${a.level === "danger" ? "danger" : ""}`, role: a.level === "danger" ? "alert" : null }, a.text)));
}

function planCard(p, current) {
  const high = p.steps.some((st) => st.risk === "high") || p.alerts.some((a) => a.level === "danger");
  const confirmBtn = h("button", { class: `btn ${high ? "btn-danger-solid" : "btn-primary"}`, onclick: (e) => {
    if (high && !confirm(`Plan #${p.id} includes high-impact steps:\n\n${p.alerts.map((a) => "• " + a.text).join("\n")}\n\nRun it?`)) return;
    askRun(`/api/assistant/${p.id}/confirm`, {}, "Running…", e.currentTarget).then((r) => {
      if (r) toast(r.status === "DONE" ? `Plan #${p.id} done` : `Plan #${p.id} ${r.status.toLowerCase()}`, r.status === "DONE" ? "ok" : "bad");
    });
  } }, high ? "Run anyway" : "Confirm and run");
  const cancelBtn = h("button", { class: "btn", onclick: (e) => askRun(`/api/assistant/${p.id}/cancel`, {}, "Cancelling…", e.currentTarget) }, "Cancel");
  return h("div", { class: `card plan ${current ? "plan-current" : ""}` },
    h("div", { class: "card-title" }, h("span", {}, `Plan #${p.id}`),
      h("span", { class: "row-end" }, p.needs_confirm ? h("span", { class: "faint" }, `expires ${ago(p.expires_at)}`) : h("span", { class: "faint" }, ago(p.created_at)),
        chip(p.status.toLowerCase(), PLAN_KIND[p.status] || ""))),
    h("div", { class: "plan-request" }, p.request),
    p.reply ? h("div", { class: `plan-reply ${p.status === "CLARIFY" ? "clarify" : ""}` }, p.reply) : null,
    planAlerts(p),
    planSteps(p),
    p.needs_confirm ? h("div", { class: "actions" }, confirmBtn, cancelBtn,
      h("span", { class: "hint" }, "Runs once, through the same handlers as the buttons and Telegram commands.")) : null,
    p.model ? h("div", { class: "faint plan-model" }, `${p.source} · ${p.model}`) : null);
}

function renderAsk(el) {
  if (!state.ask) {
    el.append(emptyCard("Loading…"));
    loadAsk().then(() => state.view === "ask" && render());
    return;
  }
  const { enabled, plans, error } = state.ask;
  const input = h("textarea", { class: "editor ask-input", maxlength: "1000", rows: "3", id: "ask-input",
    placeholder: "e.g. hold every reply older than an hour, then show me the queue", disabled: !enabled,
    oninput: (e) => { state.askText = e.target.value; } });
  input.value = state.askText;
  const go = h("button", { class: "btn btn-primary", disabled: !enabled }, "Plan it", h("span", { class: "kbd" }, "⌘↵"));
  const submit = () => {
    const text = input.value.trim();
    if (!text) return input.focus();
    askRun("/api/assistant", { request: text }, "Planning…", go).then((p) => {
      if (!p) return;
      state.askText = "";
      if (["FAILED", "REFUSED"].includes(p.status)) toast(`Plan #${p.id} ${p.status.toLowerCase()}. Nothing ran.`, "bad");
      else if (p.status === "DONE") toast(`Answered (#${p.id})`);
    });
  };
  go.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submit(); } });
  const pending = plans.filter((p) => p.needs_confirm);
  const rest = plans.filter((p) => !p.needs_confirm);
  el.classList.add("stack");
  el.append(...[
    h("div", { class: "card ask" },
      h("div", { class: "card-title" }, "What should TwiX do?", chip(enabled ? "assistant on" : "assistant off", enabled ? "ok" : "")),
      !enabled ? h("div", { class: "notices" }, h("div", { class: "notice" }, "The assistant is off. Turn it on in Settings → Assistant.")) : null,
      error ? h("div", { class: "notices" }, h("div", { class: "notice danger" }, `Could not load plans: ${error}`)) : null,
      input,
      h("div", { class: "ask-examples" }, ASK_EXAMPLES.map((t) => h("button", { class: "chip ask-chip", disabled: !enabled,
        onclick: () => { state.askText = t; input.value = t; input.focus(); } }, t))),
      h("div", { class: "actions" }, go,
        h("span", { class: "hint" }, "Read-only questions answer at once. Anything that changes the queue or system waits for your confirm."))),
    ...pending.map((p, i) => planCard(p, i === 0)),
    rest.length ? h("div", { class: "section-label" }, "History") : null,
    ...rest.map((p) => planCard(p, false)),
    !plans.length ? emptyCard("No requests yet. Plans and their results are kept here.") : null,
  ].filter(Boolean));
}

// ---- loop ----
function render() {
  const v = VIEWS[state.view];
  $("view-title").textContent = v.title;
  $("view-sub").textContent = v.sub;
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === state.view));
  const el = $("view");
  // Animate the entrance only when the view changes, not on the 10 s refresh.
  el.className = state.renderedView === state.view ? "view" : "view enter";
  state.renderedView = state.view;
  el.replaceChildren();
  hideTip();
  if (state.authFailed) {
    el.append(emptyCard("Access token missing or out of date. Open the URL printed by the dashboard server (python -m services.dashboard.main)."));
    return;
  }
  v.render(el);
}

// Each refresh gets a sequence number; only the newest response may update the screen.
let refreshSeq = 0;
async function refresh(force = false) {
  if (!token) {
    state.authFailed = true;
    setConn(false, "No token");
    render();
    return;
  }
  const seq = ++refreshSeq;
  try {
    const [o, q] = await Promise.all([api("/api/overview"), api(`/api/queue?scope=${state.scope}`)]);
    if (seq !== refreshSeq) return;
    state.overview = o;
    state.queue = q;
    if (state.lookup) {
      const fresh = q.find((r) => r.id === state.lookup.id);
      if (fresh) state.lookup = fresh;
    }
    state.authFailed = false;
    renderChrome(o);
    notify(o);
    setConn(true, `Updated ${new Date().toLocaleTimeString()}`);
    // Don't redraw under the operator's cursor while they are typing or mid-edit.
    const typing = ["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName);
    if (state.view === "ask" && !typing && !state.pendingActions) await loadAsk();
    if (force || state.view === "overview" || ((state.view === "review" || state.view === "ask") && !typing && !state.draftDirty)) render();
  } catch (e) {
    if (seq !== refreshSeq) return;
    setConn(false, state.authFailed ? "Token rejected" : `Offline · ${e.message}`);
    if (state.authFailed) render();
  }
}

document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => {
  if (state.draftDirty && !confirm("Discard unsaved edits?")) return;
  state.draftDirty = false;
  state.view = b.dataset.view;
  render();
}));
$("btn-pause").addEventListener("click", () => act("/api/control/pause", {}));
$("btn-resume").addEventListener("click", () => act("/api/control/resume", {}));
$("btn-kill").addEventListener("click", () => {
  if (confirm("Kill switch: pause now and block new dispatches?")) act("/api/control/killswitch", {});
});
for (const id of ["mode-active", "mode-away"]) {
  $(id).addEventListener("click", (e) => act("/api/control/mode", { mode: e.currentTarget.dataset.mode }));
}
$("btn-alerts").addEventListener("click", async () => {
  if (!("Notification" in window)) return;
  if (state.alerts && Notification.permission === "granted") {
    state.alerts = false;
  } else {
    state.alerts = (await Notification.requestPermission()) === "granted";
    if (!state.alerts) toast("Notifications are blocked in this browser", "bad");
  }
  localStorage.setItem("twix-alerts", state.alerts ? "on" : "off");
  renderAlertsButton();
});
window.addEventListener("beforeunload", (e) => { if (state.draftDirty) e.preventDefault(); });

renderAlertsButton();
render();
refresh();
setInterval(refresh, 10000);

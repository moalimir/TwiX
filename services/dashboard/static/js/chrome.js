"use strict";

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

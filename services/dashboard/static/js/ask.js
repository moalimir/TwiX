"use strict";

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

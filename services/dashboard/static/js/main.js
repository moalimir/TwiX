"use strict";

// ---- views (each render function lives in its own file) ----
const VIEWS = {
  setup: { title: "Setup", sub: "First run, top to bottom: sign in the primary and a burner, choose what to discover, run a dry run, start the services. Each step turns green when done", render: renderSetup },
  overview: { title: "Overview", sub: "Live state of discovery, review, dispatch and audits. Read-only; Pause or Kill switch at the top stops sending", render: renderOverview },
  ask: { title: "Ask", sub: "Describe what you want; the model proposes allow-listed commands and nothing runs until you confirm", render: renderAsk },
  review: { title: "Review", sub: "Approve, edit, hold or drop drafts. Approved items wait for the scheduler; nothing is sent from this page · keys J/K, A, E, H, D", render: renderReview },
  reports: { title: "Reports", sub: "Throughput, acceptance, quality, breakers, strategy and audience. Read-only", render: renderReports },
  activity: { title: "Activity", sub: "What TwiX did and why: decisions, ledger, audits, discovery, outcomes and candidates. Read-only", render: renderActivity },
  compose: { title: "Compose", sub: "Write your own posts, queue likes, follows and drafts, and settle sends with an unknown outcome. Nothing is sent from this page; the scheduler sends what is queued", render: renderCompose },
  health: { title: "Health & runs", sub: "Probes, one-shot runs and browser checks. Runs only read X or open a sign-in window; none of them posts", render: renderHealth },
  settings: { title: "Settings", sub: "Discovery, schedule, budgets, gate, models, content, learning and audits. Saved to settings.local.yaml; live sending stays locked here", render: renderSettings },
};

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

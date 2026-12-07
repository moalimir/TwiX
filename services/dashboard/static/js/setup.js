"use strict";

// ---- setup: the first-run checklist ----
let setupTimer = null;

function setupStep(step, n, jobs) {
  const status = step.ok === true ? chip("Done", "ok") : step.ok === false ? chip("To do", "bad")
    : chip(step.optional ? "Optional" : "When ready");
  const body = [h("div", { class: "subtle" }, step.detail), h("div", { class: "hint" }, step.hint)];
  if (step.settings) {
    const open = h("button", { class: "btn btn-small" }, `Open Settings → ${step.settings}`);
    open.addEventListener("click", () => { state.settingsSection = step.settings; state.view = "settings"; render(); });
    body.push(h("div", {}, open));
  }
  if (step.jobs?.length) {
    body.push(h("div", { class: "jobs" },
      step.jobs.map((name) => h("div", { id: `setup-job-${name}` }, jobCard(jobs[name])))));
  }
  if (step.commands) {
    const copy = h("button", { class: "btn btn-small" }, "Copy commands");
    copy.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(step.commands.join("\n")); toast("Commands copied."); }
      catch { toast("Clipboard unavailable.", "bad"); }
    });
    body.push(h("pre", { class: "log" }, step.commands.join("\n")), h("div", { class: "actions" }, copy));
  }
  return h("div", { class: "card setup-step" },
    h("div", { class: "card-title" }, h("span", {}, `${n}. ${step.title}`), status), ...body);
}

// While a sign-in or discovery job runs, refresh only its card; re-check the steps once it ends.
async function pollSetupJobs(wasRunning = new Set()) {
  clearTimeout(setupTimer);
  if (state.view !== "setup") return;
  try {
    const list = await api("/api/jobs");
    for (const j of list) $(`setup-job-${j.name}`)?.replaceChildren(jobCard(j));
    const running = new Set(list.filter((j) => j.running).map((j) => j.name));
    if ([...wasRunning].some((name) => !running.has(name))) { render(); return; }
    if (running.size) setupTimer = setTimeout(() => pollSetupJobs(running), 2000);
  } catch { /* the 10 s refresh reports connection problems */ }
}

async function renderSetup(el) {
  clearTimeout(setupTimer);
  el.classList.add("stack");
  el.append(h("div", { class: "empty" }, "Checking each step…"));
  let steps, list;
  try {
    [steps, list] = await Promise.all([api("/api/setup"), api("/api/jobs")]);
  } catch (e) {
    el.replaceChildren(h("div", { class: "empty" }, e.message));
    return;
  }
  if (state.view !== "setup") return;
  const jobs = Object.fromEntries(list.map((j) => [j.name, j]));
  const done = steps.filter((s) => s.ok === true).length;
  const again = h("button", { class: "btn btn-small" }, "Check again");
  again.addEventListener("click", () => render());
  el.replaceChildren(
    h("div", { class: "card" },
      h("div", { class: "card-title" }, h("span", {}, `${done} of ${steps.length} steps done`), again),
      h("div", { class: "hint" }, "Work down the list. The buttons run the same jobs as Health & runs. Nothing is posted until you turn off dry run in Settings.")),
    ...steps.map((s, i) => setupStep(s, i + 1, jobs)));
  pollSetupJobs(new Set(list.filter((j) => j.running).map((j) => j.name)));
}

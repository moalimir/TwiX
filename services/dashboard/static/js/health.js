"use strict";

// ---- health / runs ----
function jobCard(j) {
  const kind = j.running ? "accent" : j.exit_code === 0 ? "ok" : j.exit_code == null ? "" : "bad";
  const label = j.running ? "Running" : j.exit_code == null ? "Idle" : j.exit_code === 0 ? "Done"
    : j.exit_code === -15 ? "Stopped" : `Exit ${j.exit_code}`;
  const run = h("button", { class: "btn btn-small btn-primary", disabled: j.running }, "Run");
  run.addEventListener("click", async () => { await act(`/api/jobs/${j.name}`, {}); refreshJobs(); });
  const stop = h("button", { class: "btn btn-small", disabled: !j.running }, "Stop");
  stop.addEventListener("click", async () => {
    if (j.interactive && !confirm("Stop waiting for the sign-in? Anything signed in that window will not be saved.")) return;
    await act(`/api/jobs/${j.name}/stop`, {}); refreshJobs();
  });
  const last = j.output.at(-1);
  const log = h("details", { open: state.openLogs.has(j.name) },
    h("summary", {}, `Output (${j.output.length} line${j.output.length === 1 ? "" : "s"})`),
    h("pre", { class: "log" }, j.output.slice(-80).join("\n")));
  log.addEventListener("toggle", () => { if (log.open) state.openLogs.add(j.name); else state.openLogs.delete(j.name); });
  return h("div", { class: "job" },
    h("div", { class: "job-head" }, h("strong", {}, j.label), chip(label, kind),
      h("span", { class: "faint" }, j.started_at ? `started ${ago(j.started_at)}${j.finished_at ? ` · finished ${ago(j.finished_at)}` : ""}` : "Not run yet"),
      h("span", { class: "spacer" }), run, stop),
    j.help ? h("div", { class: "job-help" }, j.help) : null,
    !j.running && j.exit_code ? h("div", { class: `job-outcome ${j.exit_code === -15 ? "" : "bad"}` }, j.outcome) : null,
    last ? h("div", { class: "job-last", title: last }, last) : null,
    j.output.length ? log : null);
}

// Job cards show in Health and in Setup; each view polls its own way.
const refreshJobs = () => (state.view === "setup" ? pollSetupJobs() : pollJobs());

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

async function renderHealth(el) {
  const run = h("button", { class: "btn btn-small btn-primary" }, "Run checks");
  const box = h("div", {}, h("div", { class: "empty" }, "Probes contact 9Router and Ollama and read each burner's last sign-in check. Run them on demand."));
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
  const copy = h("button", { class: "btn btn-small" }, "Copy dashboard token for extension");
  copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(token); toast("Token copied."); }
    catch { toast("Clipboard unavailable.", "bad"); }
  });
  el.classList.add("stack");
  el.append(
    h("div", { class: "card" }, h("div", { class: "card-title" }, h("span", {}, "Health probes"), h("span", { class: "row-end" }, title, run)), box),
    copy,
    h("div", { class: "card" }, h("div", { class: "card-title" }, "Run now"),
      h("div", { class: "hint" }, "Run discovery or an audit, or sign in and check the browser profiles: the primary (writes) and each discovery burner (reads)."),
      h("div", { id: "jobs", class: "jobs" }, h("div", { class: "empty" }, "Loading…"))));
  pollJobs();
}

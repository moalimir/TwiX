"use strict";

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

"use strict";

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
    const a = watch(h("input", { ...numAttrs, max: f.path === "mode.waking_hours" ? 23 : numAttrs.max, id, value: v?.[0] ?? "", "aria-label": `${f.label}, first value` }));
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

"use strict";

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
      ["Interest", (r) => num(r.interest_score, 2), "num"], ["Mutual", (r) => (r.mutual_ratio == null ? "—" : pct(Math.round(r.mutual_ratio * 100))), "num"],
      ["Fit", (r) => num(r.fit_score, 2), "num"], ["Via", (r) => (r.found_via?.startsWith("hub:") ? chip("hub", "accent") : r.found_via || "—")], ["Warm-up", (r) => chip(r.warmup_status || "none", r.warmup_status && r.warmup_status !== "none" ? "accent" : "")],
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

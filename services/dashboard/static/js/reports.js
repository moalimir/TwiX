"use strict";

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

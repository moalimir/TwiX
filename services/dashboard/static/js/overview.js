"use strict";

// ---- overview ----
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

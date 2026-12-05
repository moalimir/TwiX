"use strict";

// ---- review ----
function selectedRow() {
  return state.queue.find((r) => r.id === state.selected) || (state.lookup && state.lookup.id === state.selected ? state.lookup : null);
}

function renderReview(el) {
  const lookupInput = h("input", { class: "input-inline", placeholder: "Open #id", inputmode: "numeric", "aria-label": "Open queue item by ID" });
  lookupInput.addEventListener("keydown", async (e) => {
    if (e.key !== "Enter") return;
    const id = Number(lookupInput.value.replace("#", ""));
    if (!Number.isInteger(id) || id <= 0) return toast("Enter a queue item ID", "bad");
    try {
      state.lookup = await api(`/api/queue/${id}`);
      state.selected = id;
      state.draftDirty = false;
      render();
    } catch (err) { toast(err.message, "bad"); }
  });
  el.append(h("div", { class: "toolbar" },
    h("div", { class: "tabs" }, [["open", "Open"], ["recent", "Recent (all statuses)"]].map(([k, label]) =>
      h("button", { class: `tab ${state.scope === k ? "active" : ""}`, onclick: async () => { state.scope = k; await refresh(true); } }, label))),
    h("span", { class: "spacer" }), lookupInput));
  if (!state.queue.length && !state.lookup) {
    return el.append(emptyCard(state.scope === "open" ? "Nothing to review. New drafts appear here and in Telegram." : "No queue items yet."));
  }
  if (!selectedRow()) state.selected = state.queue[0]?.id ?? state.lookup?.id;
  const items = state.lookup && !state.queue.some((r) => r.id === state.lookup.id) ? [state.lookup, ...state.queue] : state.queue;
  const list = h("div", { class: "qlist" }, items.map((r) =>
    h("button", { class: `qitem ${r.id === state.selected ? "active" : ""}`, onclick: () => select(r.id) },
      h("div", { class: "qitem-head" }, chip(r.media_count ? `${r.action_type} + media` : r.action_type, "accent"), chip(`T${r.autonomy_tier}`),
        r.status !== "PENDING_REVIEW" ? chip(r.status, STATUS_KIND[r.status]) : null,
        r.injection_flag ? chip("INJECTION", "bad") : null, h("span", { class: "qitem-id" }, `#${r.id}`)),
      h("div", { class: "qitem-text" }, r.content || r.target_user_id || r.target_tweet_id || "—"),
      r.expires_at && ["PENDING_REVIEW", "HELD", "AUTO_RELEASED"].includes(r.status) ? h("div", { class: "kpi-foot" }, `expires ${ago(r.expires_at)}`) : null)));
  el.append(h("div", { class: "review" }, list, h("div", { id: "detail" })));
  renderDetail();
}

function select(id) {
  if (state.draftDirty && !confirm("Discard unsaved edits?")) return;
  state.selected = id;
  state.draftDirty = false;
  render();
}

async function loadThumbs(r, box) {
  for (let i = 0; i < r.media_count; i++) {
    try {
      const res = await fetch(`/api/queue/${r.id}/media/${i}`, { headers: { "X-TwiX-Token": token } });
      if (!res.ok) throw new Error();
      const img = h("img", { alt: `Attachment ${i + 1} of draft #${r.id}` });
      img.src = URL.createObjectURL(await res.blob());
      img.addEventListener("load", () => URL.revokeObjectURL(img.src), { once: true });
      box.append(img);
    } catch { box.append(chip(`Attachment ${i + 1} unavailable`, "bad")); }
  }
}

function renderDetail() {
  const box = $("detail");
  if (!box) return;
  box.replaceChildren();
  const r = selectedRow();
  if (!r) return;
  const open = ["PENDING_REVIEW", "HELD", "AUTO_RELEASED"].includes(r.status);
  const c = h("div", { class: "card" });
  c.append(h("div", { class: "card-title" }, h("span", {}, `#${r.id} · ${r.action_type} · ${r.source}`), chip(r.status, STATUS_KIND[r.status])));

  if (r.src_text) {
    const replies = Array.isArray(r.src_replies) ? r.src_replies : [];
    c.append(h("div", { class: "source" },
      h("div", { class: "source-head" }, chip("Untrusted source", "warn"), h("strong", {}, `@${r.src_author || "unknown"}`),
        r.src_followers != null ? h("span", {}, `${r.src_followers} followers`) : null,
        h("span", { class: "qitem-id" }, ago(r.src_posted_at))),
      r.src_bio ? h("div", { class: "reply" }, r.src_bio) : null,
      h("div", { class: "source-text" }, r.src_text),
      replies.length ? h("div", { class: "replies" }, replies.map((p) => h("div", { class: "reply" }, h("strong", {}, `@${p.handle || "?"} `), p.text || ""))) : null));
  }
  if (r.source_url) {
    c.append(h("div", { class: "section-label" }, "Cited source"),
      h("div", { class: "source" }, h("div", { class: "mono" }, r.source_url),
        r.source_excerpt ? h("div", { class: "source-text subtle" }, r.source_excerpt) : null));
  }
  const xLink = r.target_tweet_id ? `https://x.com/i/status/${encodeURIComponent(r.target_tweet_id)}`
    : r.target_user_id ? `https://x.com/i/user/${encodeURIComponent(r.target_user_id)}` : null;
  c.append(h("div", { class: "details" }, (r.details || []).filter((d) => !d.startsWith("https://")).map((d) => chip(d)),
    r.scheduled_for ? chip(`Scheduled ${local(r.scheduled_for)}`) : null,
    r.strategy ? chip(`Play: ${r.strategy}`) : null,
    r.executed_tweet_id ? h("a", { class: "chip ok", href: `https://x.com/i/status/${encodeURIComponent(r.executed_tweet_id)}`, target: "_blank", rel: "noopener noreferrer" }, "Posted ↗") : null,
    xLink ? h("a", { class: "chip accent", href: xLink, target: "_blank", rel: "noopener noreferrer" }, "Open target on X ↗") : null));
  if (r.media_count) {
    const thumbs = h("div", { class: "thumbs" });
    c.append(thumbs);
    loadThumbs(r, thumbs);
  }

  let editor = null;
  if (r.content !== null) {
    c.append(h("div", { class: "section-label" }, r.action_type === "thread" ? "Thread (review only)" : "Draft"));
    const count = h("span", { class: "count" });
    editor = h("textarea", { class: "editor", id: "editor", spellcheck: "true", value: r.content, readonly: !open, "aria-label": "Draft text" });
    const update = () => {
      const n = [...editor.value].length;
      count.textContent = `${n} / 280`;
      count.classList.toggle("over", n > 280 && r.action_type !== "thread");
    };
    let held = false;
    editor.addEventListener("input", async () => {
      state.draftDirty = editor.value !== r.content;
      update();
      // Like Telegram's Edit button: hold the item so nothing dispatches the old text mid-edit.
      if (!held && ["PENDING_REVIEW", "AUTO_RELEASED"].includes(r.status)) {
        held = true;
        try { await api(`/api/queue/${r.id}/hold`, {}); r.status = "HELD"; } catch { held = false; }
      }
    });
    update();
    c.append(editor, h("div", { class: "editor-foot" }, h("span", {}, open ? "Editing holds the item. Saved edits stay Tier 3 and need approval." : "Closed item, read only."), count));
  }
  if (r.linter_flags && r.linter_flags !== "[]") c.append(h("div", { class: "hint" }, `Lint: ${r.linter_flags}`));
  if (open) {
    c.append(h("div", { class: "actions" },
      h("button", { class: "btn btn-ok", disabled: !r.can_approve, onclick: approveSelected }, "Approve ", h("span", { class: "kbd" }, "A")),
      editor ? h("button", { class: "btn", onclick: saveEdit }, "Save edit ", h("span", { class: "kbd" }, "E")) : null,
      h("button", { class: "btn", disabled: r.status === "HELD", onclick: () => queueAct("hold") }, "Hold ", h("span", { class: "kbd" }, "H")),
      h("button", { class: "btn btn-danger", onclick: () => queueAct("drop") }, "Drop ", h("span", { class: "kbd" }, "D"))));
  }
  box.append(c);
}

async function approveSelected() {
  const r = selectedRow();
  if (!r || !r.can_approve) return;
  if (state.draftDirty) return toast("Save the edit first, then approve the saved text.", "bad");
  await act(`/api/queue/${r.id}/approve`, { revision: r.revision });
}
async function saveEdit() {
  const r = selectedRow();
  const editor = $("editor");
  if (!r || !editor) return;
  const res = await act(`/api/queue/${r.id}/edit`, { text: editor.value });
  if (res) state.draftDirty = false;
}
async function queueAct(action) {
  const r = selectedRow();
  if (!r) return;
  if (action === "drop" && !confirm(`Drop #${r.id}?`)) return;
  if (await act(`/api/queue/${r.id}/${action}`, {})) state.draftDirty = false;
}

document.addEventListener("keydown", (e) => {
  if (state.view !== "review" || e.metaKey || e.ctrlKey || e.altKey) return;
  if (["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName)) {
    if (e.key === "Escape") document.activeElement.blur();
    return;
  }
  const i = state.queue.findIndex((r) => r.id === state.selected);
  const key = e.key.toLowerCase();
  if (key === "j" && i < state.queue.length - 1) select(state.queue[i + 1].id);
  else if (key === "k" && i > 0) select(state.queue[i - 1].id);
  else if (key === "a") approveSelected();
  else if (key === "e") { e.preventDefault(); $("editor")?.focus(); }
  else if (key === "h") queueAct("hold");
  else if (key === "d") queueAct("drop");
});

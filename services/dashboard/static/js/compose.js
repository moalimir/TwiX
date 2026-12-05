"use strict";

// ---- compose ----
let formSeq = 0;
function form(title, hint, fields, submit, label = "Submit") {
  const inputs = {};
  const body = fields.map(([key, lbl, type, extra = {}]) => {
    const id = `f${++formSeq}`;
    const input = type === "textarea" ? h("textarea", { class: "input", id, ...extra })
      : type === "select" ? h("select", { class: "select input", id }, extra.options.map((o) => h("option", { value: o }, o)))
      : h("input", { class: "input", id, type, ...extra });
    inputs[key] = input;
    return h("div", { class: "field" }, h("label", { for: id }, lbl), input);
  });
  const button = h("button", { class: "btn btn-primary" }, label);
  button.addEventListener("click", async () => {
    button.disabled = true;
    const values = Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value.trim()]));
    const res = await submit(values);
    button.disabled = false;
    if (res) {
      Object.values(inputs).forEach((i) => { if (i.tagName !== "SELECT") i.value = ""; });
      if (res.id && title !== "Engage") { state.selected = res.id; state.scope = "open"; }
    }
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, title), hint ? h("div", { class: "hint" }, hint) : null, body, button);
}

function mediaForm() {
  const file = h("input", { type: "file", accept: "image/jpeg,image/png,image/gif,image/webp", id: "media-file", class: "input" });
  const preview = h("div", { class: "file-pick" }, "No image selected");
  const caption = h("textarea", { class: "input", id: "media-caption", maxlength: "280" });
  const button = h("button", { class: "btn btn-primary" }, "Queue media post");
  file.addEventListener("change", () => {
    preview.replaceChildren(file.files[0] ? `${file.files[0].name} · ${(file.files[0].size / 1024).toFixed(0)} KB` : "No image selected");
    if (file.files[0]) {
      const img = h("img", { alt: "Selected image preview" });
      img.src = URL.createObjectURL(file.files[0]);
      preview.append(img);
    }
  });
  button.addEventListener("click", async () => {
    const f = file.files[0];
    if (!f) return toast("Choose an image", "bad");
    if (f.size > 5 * 1024 * 1024) return toast("Images are limited to 5 MB", "bad");
    button.disabled = true;
    const data = await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1]);
      reader.readAsDataURL(f);
    });
    const res = await act("/api/compose/media", { caption: caption.value.trim(), data });
    button.disabled = false;
    if (res) { file.value = ""; caption.value = ""; preview.replaceChildren("No image selected"); }
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, "Media post"),
    h("div", { class: "hint" }, "Same as forwarding an image to the bot. Live media posting needs a verified adapter; until then it dry-runs."),
    h("div", { class: "field" }, h("label", { for: "media-file" }, "Image (JPEG, PNG, GIF, WebP · up to 5 MB)"), file), preview,
    h("div", { class: "field" }, h("label", { for: "media-caption" }, "Caption (1–280 characters, no links)"), caption), button);
}

function renderCompose(el) {
  el.append(h("div", { class: "grid grid-2" },
    form("Original post", "Queued as Tier 3 for review. Leave the time empty for the evergreen buffer.",
      [["text", "Text", "textarea", { maxlength: "4000" }], ["scheduled_for", "Schedule (ISO time with offset, optional)", "text", { placeholder: "2026-12-06T14:00:00Z" }]],
      (v) => act("/api/compose/post", v), "Queue post"),
    mediaForm(),
    form("Sourced original", "Drafts in post voice from public material. Numbers must appear verbatim in the excerpt.",
      [["url", "HTTPS source URL", "url"], ["excerpt", "Public excerpt (up to 3500 characters)", "textarea", { maxlength: "3500" }]],
      (v) => act("/api/compose/draft_public", v), "Draft original"),
    form("Draft from topic", "Uses llm.local_ideation_model, or the configured provider when it is null.",
      [["topic", "Topic or seed", "text", { maxlength: "500" }]], (v) => act("/api/compose/draft", v), "Draft"),
    form("Reply help", "Needs content.reply_help_enabled and a fresh discovered post.",
      [["tweet_id", "Post ID", "text", { inputmode: "numeric" }]], (v) => act("/api/compose/reply_help", v), "Draft reply"),
    form("Engage", "Likes and bookmarks are Tier 1; follows and unfollows go to review.",
      [["kind", "Action", "select", { options: ["like", "bookmark", "follow", "unfollow"] }],
        ["target", "Post ID (like, bookmark) or user ID (follow, unfollow)", "text", { inputmode: "numeric" }]],
      (v) => act(`/api/compose/${v.kind}`, { target: v.target }), "Queue"),
    form("Warm-up response", "Record that a warmed-up account liked or replied back (Telegram /response).",
      [["user_id", "User ID", "text", { inputmode: "numeric" }], ["response_kind", "Response", "select", { options: ["like", "reply"] }],
        ["evidence_id", "Evidence post ID", "text", { inputmode: "numeric" }]],
      (v) => act("/api/compose/response", v), "Record"),
    privateReplyForm(),
    form("Reconcile", "Record whether an uncertain action actually posted, then resume.",
      [["id", "Queue item ID", "text", { inputmode: "numeric" }], ["outcome", "Outcome", "select", { options: ["sent", "unsent"] }],
        ["tweet_id", "Posted ID (sent only, optional)", "text", { inputmode: "numeric" }]],
      (v) => act("/api/control/reconcile", { id: Number(v.id), outcome: v.outcome, tweet_id: v.tweet_id || null }), "Record"),
  ));
}

function privateReplyForm() {
  const goal = h("input", { class: "input", id: "pr-goal", maxlength: "500", autocomplete: "off" });
  const excerpt = h("textarea", { class: "input", id: "pr-excerpt", maxlength: "3500", autocomplete: "off" });
  const hosted = h("input", { type: "checkbox", id: "pr-hosted", class: "switch" });
  hosted.checked = !!state.overview?.llm?.private_replies_hosted;
  const out = h("div", { class: "result", hidden: true });
  const button = h("button", { class: "btn btn-primary" }, "Preview reply");
  button.addEventListener("click", async () => {
    out.hidden = true;
    button.disabled = true;
    const res = await act("/api/private_reply", { goal: goal.value.trim(), excerpt: excerpt.value.trim(), hosted: hosted.checked }, { quiet: true });
    button.disabled = false;
    if (!res) return;
    const copy = h("button", { class: "btn btn-small" }, "Copy");
    copy.addEventListener("click", () => navigator.clipboard.writeText(res.text || "").then(() => toast("Copied")));
    out.replaceChildren(h("div", { class: "result-head" }, chip(res.decision, res.decision === "draft" ? "ok" : "warn"), h("span", { class: "faint" }, `via ${res.provider || "?"}`), res.text ? copy : null),
      res.text ? h("div", { class: "result-text" }, res.text) : null, h("div", { class: "hint" }, res.rationale));
    out.hidden = false;
  });
  return h("div", { class: "card" }, h("div", { class: "card-title" }, "Private reply"),
    h("div", { class: "hint" }, "Preview only. The excerpt and reply are never queued, logged or stored. Send the final message yourself."),
    h("div", { class: "field" }, h("label", { for: "pr-goal" }, "Goal (up to 500 characters)"), goal),
    h("div", { class: "field" }, h("label", { for: "pr-excerpt" }, "Inbound excerpt (up to 3500 characters)"), excerpt),
    h("label", { class: "toggle-row", for: "pr-hosted" }, hosted, h("span", {}, "Use the configured provider instead of local Ollama")),
    button, out);
}

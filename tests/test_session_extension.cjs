const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../extension/twix-session/jobs.js")).href);

function fakes({ stored }) {
  const calls = [];
  return {
    calls,
    cookies: { get: async ({ name }) => { assert.equal(name, "twid"); return { value: "u%3D22" }; } },
    storage: { get: async () => stored, set: async (v) => Object.assign(stored, v) },
    fetch: async () => { throw new Error("unexpected request"); },
  };
}

test("port validation", async () => {
  const { validPort } = await load();
  assert.equal(validPort("8787"), 8787);
  assert.equal(validPort(80), null);
  assert.equal(validPort("8787.5"), null);
});

const SPEC = require("../extension/twix-session/x_actions.json");

test("action URLs come from the shared spec", async () => {
  const { urlFor } = await load();
  assert.equal(urlFor({ action: "reply", target_tweet_id: "5", content: "a & b" }, SPEC), "https://x.com/intent/post?in_reply_to=5&text=a%20%26%20b");
  assert.equal(urlFor({ action: "post", content: "hi" }, SPEC), "https://x.com/intent/post?text=hi");
  assert.equal(urlFor({ action: "unfollow", target_user_id: "7" }, SPEC), "https://x.com/i/user/7");
  assert.equal(urlFor({ action: "like", target_tweet_id: "9" }, SPEC), "https://x.com/i/status/9");
});

test("runs claimed jobs only when turned on, and reports each outcome", async () => {
  const { runJobs } = await load();
  const queue = [{ id: 1, action: "like", target_tweet_id: "9" }, { id: 2, action: "post", content: "x" }];
  const f = fakes({ stored: { token: "tok", execute: true } });
  f.fetch = async (url, opts) => {
    f.calls.push({ url, body: JSON.parse(opts.body) });
    const job = url.endsWith("/claim") ? queue.shift() ?? null : undefined;
    return { ok: true, status: 200, json: async () => ({ job }) };
  };
  const ran = [];
  const execute = async (job) => { ran.push(job.id); if (job.id === 2) throw new Error("boom"); return { ok: true }; };
  assert.equal(await runJobs({ ...f, execute }), 2);
  assert.deepEqual(ran, [1, 2]);
  const results = f.calls.filter((c) => c.url.endsWith("/result")).map((c) => c.body);
  assert.deepEqual(results[0], { id: 1, ok: true });
  assert.match(results[1].error, /boom/);
  assert.equal(f.calls[0].body.twid, "u%3D22");
  const off = fakes({ stored: { token: "tok" } });
  assert.equal(await runJobs({ ...off, execute }), 0);
  assert.equal(off.calls.length, 0);
});

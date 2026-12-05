const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../services/dashboard/static/app.js"), "utf8");

for (const [action, stopButton, endpoint] of [
  ['act("/api/compose/draft", {})', "btn-pause", "/api/control/pause"],
  ['askRun("/api/assistant/1/confirm", {})', "btn-kill", "/api/control/killswitch"],
]) {
  test(`${stopButton} sends its request while a dashboard action is pending`, async () => {
    const clicks = new Map();
    const pending = new Map();
    const messages = [];
    function fetch(path, options) {
      assert.equal(options.method, "POST");
      return new Promise(resolve => pending.set(path, message =>
        resolve({ ok: true, json: async () => ({ message }) })));
    }
    const document = {
      addEventListener() {},
      querySelectorAll: () => [],
      getElementById: id => ({ addEventListener: (_, fn) => clicks.set(id, fn) }),
      body: { classList: { add() {}, toggle() {} } },
    };
    const context = vm.createContext({
      fetch, document, messages, confirm: () => true, URLSearchParams, location: { hash: "" },
      window: { addEventListener() {} }, localStorage: { getItem() {} }, setInterval() {},
    });
    vm.runInContext(app + `
      function render() {}
      function renderAlertsButton() {}
      async function refresh() {}
      async function loadAsk() {}
      function toast(message) { messages.push(message); }
    `, context);

    const original = vm.runInContext(action, context);
    const [finishOriginal] = pending.values();
    clicks.get(stopButton)();
    assert.ok(pending.has(endpoint), "control must reach the server immediately");
    pending.get(endpoint)("PAUSED");
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(messages, ["PAUSED"]);
    await clicks.get("btn-resume")();
    assert.equal(pending.has("/api/control/resume"), false, "original action still owns the busy guard");
    finishOriginal("Done");
    await original;
    const resume = clicks.get("btn-resume")();
    pending.get("/api/control/resume")("ACTIVE");
    await resume;
  });
}

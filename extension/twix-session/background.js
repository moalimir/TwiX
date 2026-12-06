import { runJobs, urlFor } from './jobs.js';
import { runJob } from './page_actions.js';

const deps = () => ({ cookies: chrome.cookies, storage: chrome.storage.local, fetch: (...args) => fetch(...args) });
const schedule = () => chrome.alarms.create('jobs', { periodInMinutes: 0.5 });
let spec;
let busy = false;

function loaded(tabId, ms = 45000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { chrome.tabs.onUpdated.removeListener(listen); reject(new Error('page did not load')); }, ms);
    function listen(id, info) {
      if (id === tabId && info.status === 'complete') {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(listen);
        resolve();
      }
    }
    chrome.tabs.onUpdated.addListener(listen);
  });
}

// One action in its own minimized window, closed afterwards.
async function execute(job) {
  spec ??= await (await fetch(chrome.runtime.getURL('x_actions.json'))).json();
  const win = await chrome.windows.create({ url: urlFor(job, spec), focused: false, state: 'minimized' });
  const tabId = win.tabs[0].id;
  try {
    try {
      await loaded(tabId);
    } catch {
      return { error: 'x.com did not load', not_sent: true };
    }
    const [{ result }] = await chrome.scripting.executeScript({ target: { tabId }, func: runJob, args: [job, spec] });
    return result ?? { error: 'no result from the page' };
  } finally {
    await chrome.windows.remove(win.id).catch(() => {});
  }
}

async function jobs() {
  if (busy) return;
  busy = true;
  try {
    await runJobs({ ...deps(), execute });
  } finally {
    busy = false;
  }
}

chrome.runtime.onInstalled.addListener(schedule);
chrome.runtime.onStartup.addListener(schedule);
chrome.alarms.onAlarm.addListener(({ name }) => { if (name === 'jobs') return jobs(); });
chrome.action.onClicked.addListener(() => chrome.runtime.openOptionsPage());

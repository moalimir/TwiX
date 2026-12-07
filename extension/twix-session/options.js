import { DEFAULT_PORT, validPort } from './jobs.js';

const $ = (id) => document.getElementById(id);
const show = (last) => {
  if (!last) return;
  $('status').textContent = `${last.message} · ${new Date(last.at).toLocaleString()}`;
  $('status').className = last.ok ? 'ok' : 'bad';
};

const stored = await chrome.storage.local.get(['token', 'port', 'execute', 'lastJob']);
$('execute').checked = stored.execute === true;
const showJob = (j) => { if (j) $('job').textContent = `Last action: ${j.action} · ${j.message} · ${new Date(j.at).toLocaleString()}`; };
showJob(stored.lastJob);
$('port').value = stored.port ?? DEFAULT_PORT;
if (stored.token) $('token').placeholder = 'Saved. Paste a new token to replace it.';


$('save').addEventListener('click', async () => {
  const port = validPort($('port').value);
  if (!port) return show({ message: 'Port must be between 1024 and 65535', ok: false, at: Date.now() });
  const update = { port, execute: $('execute').checked };
  if ($('token').value.trim()) update.token = $('token').value.trim();
  await chrome.storage.local.set(update);
  $('token').value = '';
  show({ message: 'Settings saved', ok: true, at: Date.now() });
});
chrome.storage.onChanged.addListener((changes) => showJob(changes.lastJob?.newValue));

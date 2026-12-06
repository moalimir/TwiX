// Claims TwiX actions from the dashboard and runs them in this (primary) Chrome profile.
export const DEFAULT_PORT = 8787;

export function validPort(value) {
  const port = Number(value);
  return Number.isInteger(port) && port >= 1024 && port <= 65535 ? port : null;
}

export function urlFor(job, spec) {
  const text = encodeURIComponent(job.content || '');
  const urls = spec.urls;
  if (job.action === 'post') return urls.post.replace('{text}', text);
  if (job.action === 'reply') return urls.reply.replace('{tweet_id}', job.target_tweet_id).replace('{text}', text);
  if (job.action === 'follow' || job.action === 'unfollow') return urls.user.replace('{user_id}', job.target_user_id);
  return urls.status.replace('{tweet_id}', job.target_tweet_id);
}

// Runs up to `limit` waiting jobs. `execute(job)` performs one and returns its outcome object.
export async function runJobs({ cookies, storage, fetch, execute, limit = 5 }) {
  const { token, port, execute: enabled } = await storage.get(['token', 'port', 'execute']);
  if (!enabled || !token) return 0;
  const twid = (await cookies.get({ url: 'https://x.com', name: 'twid' }))?.value;
  if (!twid) return 0;
  const base = `http://127.0.0.1:${validPort(port) ?? DEFAULT_PORT}`;
  const call = (path, body) => fetch(`${base}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-TwiX-Token': token },
    body: JSON.stringify(body),
  });
  let ran = 0;
  for (; ran < limit; ran++) {
    let job;
    try {
      const res = await call('/api/browser/claim', { twid });
      if (!res.ok) break;  // not the primary profile, or the dashboard is down
      ({ job } = await res.json());
    } catch {
      break;
    }
    if (!job) break;
    let outcome;
    try {
      outcome = await execute(job);
    } catch (error) {
      outcome = { error: `extension: ${String(error?.message || error).slice(0, 150)}` };
    }
    await call('/api/browser/result', { id: job.id, ...outcome }).catch(() => {});
    await storage.set({ lastJob: { action: job.action, ok: !outcome.error, message: outcome.error || 'done', at: new Date().toISOString() } });
  }
  return ran;
}

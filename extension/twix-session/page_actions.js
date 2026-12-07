// Runs inside an x.com tab (injected by background.js) and performs one claimed TwiX action.
// Self-contained: chrome.scripting serializes this function, so it cannot use imports.
// Returns {tweet_id}, {ok: true}, or {error, not_sent?, pause?}. `not_sent` means nothing was clicked.
export async function runJob(job, spec) {
  const S = spec.selectors;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const jitter = (low, high) => sleep(low + Math.random() * (high - low));
  // /i/user/{id} redirects to the handle; the new app labels its follow control with it
  const shownHandle = (location.pathname.match(/^\/(\w{1,15})$/) || [])[1] || '';
  const fill = (sel) => sel.replaceAll('{tweet_id}', job.target_tweet_id || '').replaceAll('{user_id}', job.target_user_id || '').replaceAll('{handle}', shownHandle);
  const text = (el) => (el.value ?? el.innerText).trim(); // the new app's composer is a textarea
  const find = async (sel, root = document, ms = 15000) => {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(300)) {
      const el = root.querySelector(sel);
      if (el) return el;
    }
    return null;
  };
  const stop = (error, pause = false) => ({ error, not_sent: true, pause });
  const click = async (el) => { el.scrollIntoView({ block: 'center' }); await jitter(300, 900); el.click(); };
  const statusId = (href) => ((href || '').match(/\/status\/(\d{1,20})/) || [])[1];

  const path = location.pathname.replace(/\/$/, '');
  const challenged = () => spec.challenge_paths.some((p) => path === p || path.startsWith(`${p}/`)) || document.querySelector(S.challenge);
  if (challenged()) return stop('challenge shown by X', true);
  const account = await find(S.account);
  if (challenged()) return stop('challenge shown by X', true);
  if (!account) return stop('login required: this Chrome profile is signed out', true);
  // a narrow window collapses the sidebar and hides the handle text; the profile link still has it
  const link = document.querySelector(S.profile_link)?.getAttribute('href') || '';
  const handle = (account.innerText.match(/@(\w{1,15})/) || link.match(/^\/(\w{1,15})$/) || [])[1] || '';
  if (!job.handle || handle.toLowerCase() !== job.handle.toLowerCase()) return stop(`wrong account: signed in as @${handle}`, true);
  await jitter(1200, 3000);

  const send = async () => {
    const button = await find(S.send);
    if (!button) return { error: 'send button not found' };
    for (let i = 0; i < 60 && (button.disabled || button.getAttribute('aria-disabled') === 'true'); i++) await sleep(1000);
    await click(button);
    const link = await find(S.sent_link, document, 15000);
    const id = statusId(link && link.getAttribute('href'));
    return id ? { tweet_id: id } : { error: 'sent but no post ID seen' };
  };

  const action = job.action;
  if (action === 'follow' || action === 'unfollow') {
    const shown = await find(`${fill(S.follow)}, ${fill(S.following)}`);
    if (!shown) return stop('profile not shown (suspended, blocked, or page changed)');
    const follow = document.querySelector(fill(S.follow));
    const following = document.querySelector(fill(S.following));
    if (action === 'follow') {
      if (following) return { ok: true };
      await click(follow);
      return (await find(fill(S.following), document, 10000)) ? { ok: true } : { error: 'follow not confirmed' };
    }
    if (follow) return { ok: true };
    await click(following);
    const confirm = await find(S.confirm, document, 5000);
    if (confirm) await click(confirm);
    return (await find(fill(S.follow), document, 10000)) ? { ok: true } : { error: 'unfollow not confirmed' };
  }
  if (action === 'post' || action === 'reply') {
    const composer = await find(S.composer);
    if (!composer || !text(composer)) return stop('composer did not open with the text (page changed)', true);
    return send();
  }
  const tweet = await find(fill(S.tweet));
  if (!tweet) return stop('post not shown (deleted, protected, or page changed)');
  if (action === 'quote') {
    const retweet = tweet.querySelector(S.retweet);
    if (!retweet) return stop('repost button not found (page changed)', true);
    await click(retweet);
    const option = await find(S.quote, document, 5000);
    if (!option) return stop('quote option not found (page changed)', true);
    await click(option);
    const composer = await find(S.composer);
    if (!composer) return { error: 'quote composer did not open' };
    composer.focus();
    document.execCommand('insertText', false, job.content);
    await jitter(600, 1400);
    if (!text(composer)) return { error: 'quote text did not enter the composer' };
    return send();
  }
  const [on, done] = action === 'like' ? [S.like, S.liked] : [S.bookmark, S.bookmarked];
  if (tweet.querySelector(done)) return { ok: true };
  const button = tweet.querySelector(on);
  if (!button) return stop(`${action} button not found (page changed)`, true);
  await click(button);
  return (await find(done, tweet, 10000)) ? { ok: true } : { error: `${action} not confirmed` };
}

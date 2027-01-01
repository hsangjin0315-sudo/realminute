const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, shownSid, ORIGIN } = require('./meeting-world.cjs');

const initial = 'example-finished-1';
const job = 'example-finished-2';
const stall = 'example-stalled';
const user = 'owner@example.com';
const principal = 'a'.repeat(64);

async function check(browser, mode) {
  const context = await browser.newContext();
  const world = meetingWorld();
  const requests = new Map();
  const recording = mode === 'recovery';
  const recordingState = Promise.withResolvers();
  const oldPost = Promise.withResolvers();
  const cleared = Promise.withResolvers();
  let expired = false;
  let stage = recording ? 'running' : mode === 'auto' ? 'awaiting_answer' : 'done';
  const postedBoth = Promise.withResolvers();
  const loggedOut = Promise.withResolvers();
  const checking = Promise.withResolvers();
  const release = Promise.withResolvers();
  const finished = Promise.withResolvers();
  const taps = [];
  const consumed = [];
  const access = [];
  const errors = [];
  const hello = (screen) => JSON.stringify({
    t: 'hello', screen, me: { id: user, name: 'Example Owner', screen: 'screen-1' },
    sessions: [], presence: { online: [], editing: {}, people: [] },
  });
  world.socket = (socket) => {
    world.sockets.push(socket);
    if (expired) return;
    socket.send(hello(3));
  };
  await world.install(context);
  await context.route(ORIGIN + '/', (route) => route.fulfill({
    contentType: 'text/html',
    body: `<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css">
      <div id="app" data-features="app-header accounts" data-user-id="${user}" data-user-email="${user}" data-logout-csrf="example"></div>
      <script type="module" src="/meetings-app.js"></script></html>`,
  }));
  await context.route('**/auth/session', (route) => route.fulfill({ status: expired ? 401 : 200, json: { user } }));
  await context.route('**/device-profile', (route) => route.fulfill({ status: expired ? 401 : 200, json: { ok: true, principal } }));
  await context.route('**/job?*', (route) => route.fulfill({
    json: { ok: true, job: { session_id: job, stage, result: {} } },
  }));
  await context.route('**/session?*part=access', async (route) => {
    const sid = new URL(route.request().url()).searchParams.get('id');
    assert.equal(route.request().headers()['x-realminute-page-user'], encodeURIComponent(user));
    access.push(sid);
    if (mode === 'refused') {
      if (sid === job) return route.fulfill({ status: 410, json: { ok: false } });
      return route.fulfill({ json: { ok: true, session: { session_id: 'wrong' } } });
    }
    if (access.length === 1 && (mode === 'expired' || mode === 'replace')) {
      checking.resolve();
      await release.promise;
    }
    if (mode === 'retry' && access.length === 1) return route.fulfill({ status: 503, json: { ok: false } });
    return route.fulfill({ json: { ok: true, session: { session_id: sid, can_edit: false } } });
  });
  await context.exposeFunction('nativeRequest', (message) => {
    if (message.action === 'getRecordingState') return recordingState.promise;
    if (message.action === 'getCapabilities') return {
      ok: true, features: ['serverSegmentUpload', 'localNotifications', 'notificationRoutes', 'logout',
        ...(recording ? ['recordingState'] : [])], serverOrigin: ORIGIN,
    };
    if (message.action === 'showNotification') {
      requests.set(message.id, message);
      if (message.sessionId === 'old-stall') oldPost.resolve(message);
      if (requests.size === 2) postedBoth.resolve();
    }
    if (message.action === 'logout') loggedOut.resolve();
    if (message.action === 'pending') return taps.length > 0;
    if (message.action === 'clear') {
      requests.clear();
      taps.length = 0;
      cleared.resolve(message.expired);
    }
    if (['next', 'confirm', 'consume'].includes(message.action)) {
      const requestId = taps[0];
      if (!requestId || message.principal !== principal) return null;
      const sessionId = requests.get(requestId)?.sessionId;
      if (message.action === 'next' && sessionId === 'old-stall') {
        checking.resolve(true);
        return release.promise.then(() => ({ requestId, sessionId }));
      }
      if (message.action === 'next') return { requestId, sessionId };
      if (requestId !== message.requestId) return false;
      if (message.action === 'consume') {
        consumed.push(sessionId);
        if (consumed.length === 2) finished.resolve();
        taps.shift();
        requests.delete(requestId);
      }
      return true;
    }
    return { ok: true, scoped: true, granted: true };
  });
  await context.addInitScript(() => {
    if (location.protocol !== 'https:') return;
    localStorage.setItem('realminute-completion-alerts', 'on');
    window.webkit = { messageHandlers: {
      realminuteNative: { async postMessage(message) {
        const payload = await window.nativeRequest(message);
        window.dispatchEvent(new CustomEvent('realminute-native-reply', { detail: { id: message.id, payload } }));
      } },
      realminuteNotifications: { postMessage: window.nativeRequest },
    } };
  });
  const page = await context.newPage();
  page.on('pageerror', (error) => errors.push(error.message));
  page.setDefaultTimeout(8000);
  const wait = (sid) => page.locator(`[data-note-sid="${sid}"]`).first().waitFor();
  const wake = (payload = {}) => page.evaluate((payload) => window.dispatchEvent(
    new CustomEvent('realminute-native-reply', { detail: { event: 'notificationOpened', payload } })), payload);
  try {
    await page.goto(ORIGIN + '/#past-' + job);
    await wait(job);
    await page.getByRole('button', { name: /^(회의록 만들기|다시 작성)$/ }).first().click();
    await page.waitForFunction(() => document.querySelector('#note-title')?.value);
    if (recording) {
      recordingState.resolve({ ok: true, active: true });
      const documentBefore = await page.evaluateHandle(() => document);
      const stalled = (session_id) => world.announce({ session_id, status: 'recording', recording_stalled: true });
      stalled('old-stall');
      const old = await Promise.race([oldPost.promise, page.waitForTimeout(8000)]);
      assert.ok(old);
      taps.push(old.id);
      await wake();
      assert.ok(await Promise.race([checking.promise, page.waitForTimeout(8000)]));
      expired = true;
      stalled('during-expiry');
      const cover = page.locator('#session-end[data-state=recording]');
      await cover.waitFor();
      await Promise.race([cleared.promise, page.waitForTimeout(8000)]);
      assert.equal(requests.size, 0);
      expired = false;
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      await cover.waitFor({ state: 'detached' });
      assert.ok(await documentBefore.evaluate((previous) => previous === document));
      release.resolve();
      await wake({ tag: old.tag });
      stage = 'done';
    }
    const row = { session_id: stall, title: 'Example stall', status: 'recording', status_bucket: 'active',
      recording_source: 'portal_recording', recording_stalled: true, owner: 'recorder@example.com', note_revision: 'r1' };
    world.sessions.set(stall, row);
    world.announce(row);
    await Promise.race([postedBoth.promise, page.waitForTimeout(8000)]);
    assert.equal(requests.size, 2);
    if (recording) assert.equal(await cleared.promise, true);
    const posted = [...requests.values()];
    assert.ok(posted.some((p) => p.title.includes('끊겼습니다')));
    assert.ok(posted.some((p) => p.title.includes(mode === 'auto' ? '확인 질문' : '작성 완료')));
    console.log(mode, 'posted', posted.map((p) => [p.title, p.sessionId]));
    await page.goto(ORIGIN + '/#past-' + initial);
    await wait(initial);
    if (mode === 'logout') {
      await page.getByRole('button', { name: '환경설정', exact: true }).click();
      const sheet = page.getByRole('dialog', { name: '환경설정' });
      await sheet.getByRole('radio', { name: '계정' }).click();
      await sheet.getByRole('button', { name: '로그아웃' }).click();
      await Promise.race([loggedOut.promise, page.waitForTimeout(8000)]);
      assert.equal(requests.size, 0, 'logout must invalidate notifications');
      return;
    }
    if (mode === 'refused' || mode === 'replace' || mode === 'expired' || mode === 'retry') {
      taps.push(...posted.map((p) => p.id));
      await wake();
      if (mode === 'replace' || mode === 'expired') {
        await Promise.race([checking.promise, page.waitForTimeout(8000)]);
        assert.equal(access.length, 1);
        if (mode === 'replace') await page.reload();
        else await page.evaluate(() => window.dispatchEvent(new Event('minutes-logout')));
        release.resolve();
      }
      if (mode === 'expired') {
        await page.waitForLoadState('networkidle');
        assert.equal(requests.size, 0);
        assert.deepEqual(consumed, []);
      } else {
        await Promise.race([finished.promise, page.waitForTimeout(12000)]);
        assert.deepEqual(consumed, posted.map((p) => p.sessionId));
      }
      if (mode === 'replace' || mode === 'retry') {
        assert.deepEqual(access, [consumed[0], ...consumed]);
        await wait(consumed.at(-1));
      } else {
        assert.equal(await shownSid(page), initial);
        assert.equal(page.url(), ORIGIN + '/#past-' + initial);
      }
      assert.deepEqual(errors, []);
      console.log(mode, 'access', access, 'consumed', consumed, 'view', await shownSid(page));
      return;
    }
    if (mode === 'auto') {
      const loaded = page.waitForEvent('load');
      world.sockets.at(-1).send(hello(4));
      await loaded;
      assert.equal(await page.evaluate(() => sessionStorage.getItem('realminute-screen-reloaded-for')), '4');
    } else if (mode === 'cold') {
      taps.push(...posted.map((p) => p.id));
      await page.goto('about:blank');
      await page.goto(ORIGIN + '/#past-' + initial);
    } else if (!recording) await page.reload();
    if (mode !== 'cold') {
      await wait(initial);
      await wake({ tag: posted[0].tag, sessionId: job });
      assert.equal(await shownSid(page), initial);
      for (const p of posted.reverse()) {
        taps.push(p.id);
        await wake();
        await wake();
        const wanted = p.title.includes('끊겼습니다') ? stall : job;
        await wait(wanted);
        assert.equal(await shownSid(page), wanted);
      }
    }
    const expected = posted.map((p) => p.title.includes('끊겼습니다') ? stall : job);
    await wait(expected.at(-1));
    assert.deepEqual(expected.slice().sort(), [job, stall]);
    assert.deepEqual(consumed, expected);
    if (recording) assert.deepEqual(access, expected);
    assert.deepEqual(access.filter((id) => expected.includes(id)), expected);
    assert.deepEqual(errors, []);
    console.log(mode, 'opened', consumed, 'view', await shownSid(page));
  } finally {
    recordingState.resolve({ ok: false });
    release.resolve();
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch();
  try {
    for (const mode of ['manual', 'auto', 'cold', 'logout', 'replace', 'expired', 'refused', 'retry', 'recovery']) {
      try { await check(browser, mode); } catch (error) { console.error(mode, error); process.exitCode = 1; }
    }
  } finally { await browser.close(); }
})();

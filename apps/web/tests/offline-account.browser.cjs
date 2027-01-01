const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { chromium } = require('playwright');

const repo = path.resolve(__dirname, '../../..');
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const step = (name) => console.log('ok ' + name);

async function until(fn, label, timeout = 30000) {
  const end = Date.now() + timeout;
  do {
    const result = await fn();
    if (result) return result;
    await delay(250);
  } while (Date.now() < end);
  throw new Error(label);
}

const stored = (page) => page.evaluate(() => new Promise((resolve, reject) => {
  const req = indexedDB.open('enp-minute-outbox', 1);
  req.onerror = () => reject(req.error);
  req.onsuccess = () => {
    const tx = req.result.transaction(['jobs', 'chunks'], 'readonly');
    const jobs = tx.objectStore('jobs').getAll();
    const chunks = tx.objectStore('chunks').getAll();
    tx.oncomplete = () => { req.result.close(); resolve({ jobs: jobs.result.map((j) => j.step), chunks: chunks.result.length }); };
  };
}));

const prepared = (page) => page.evaluate(async () => !!(await caches.match('/api/meetings/offline-shell')));
const shellNamesAccount = (page) => page.evaluate(async () =>
  (await (await caches.match('/api/meetings/offline-shell'))?.text() ?? '').includes('data-user-id'));
const save = (page) => page.getByRole('button', { name: '음성 파일 저장', exact: true });

(async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-offline-account-'));
  const host = spawn(process.env.RM_OFFLINE_PYTHON ?? 'python3', [path.join(repo, 'server/tests/offline_recording_browser_host.py'),
    process.env.RM_WEB_DIST ?? path.join(repo, 'apps/web/dist'), path.join(root, 'recordings'), 'accounts'], {
    env: { ...process.env, PYTHONPATH: path.join(repo, 'server/src') }, stdio: ['ignore', 'pipe', 'inherit'],
  });
  const [line] = await once(host.stdout, 'data');
  const origin = 'http://127.0.0.1:' + JSON.parse(line.toString()).port;
  const flag = (name, on) => on ? fs.writeFileSync(path.join(root, name), '') : fs.rmSync(path.join(root, name), { force: true });
  let ctx;
  try {
    ctx = await chromium.launchPersistentContext(path.join(root, 'browser'), {
      headless: true, args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'],
    });
    await ctx.addInitScript(() => {
      navigator.mediaDevices.getUserMedia = async () => {
        const audio = new AudioContext();
        const tone = audio.createOscillator();
        const volume = audio.createGain();
        volume.gain.value = 0.012;
        const output = audio.createMediaStreamDestination();
        tone.connect(volume).connect(output);
        tone.start();
        return output.stream;
      };
    });
    const offline = async (on) => { flag('upstream-offline', on); await ctx.setOffline(on); };
    const serverSessions = () => fs.existsSync(path.join(root, 'recordings'))
      ? fs.readdirSync(path.join(root, 'recordings')).filter((name) => /^\d{8}_/.test(name)) : [];
    const shellAt = async (page, route, label) => {
      const reply = await page.goto(origin + route);
      assert.equal(reply.status(), 200, label);
      assert.ok(reply.fromServiceWorker(), label);
      assert.equal(await page.locator('#app').getAttribute('data-device-offline'), '1', label);
    };

    let page = ctx.pages()[0];
    await page.goto(origin + '/test-login?next=/');
    await page.locator('[data-record-start]').waitFor();
    await until(() => prepared(page), 'first visit after login did not prepare the offline screen', 10000);
    assert.equal(await shellNamesAccount(page), false, 'the saved screen names no account');
    step('first visit prepares the offline screen');

    await page.evaluate(async () => {
      for (const registration of await navigator.serviceWorker.getRegistrations()) await registration.unregister();
      const old = await caches.open('realminute-offline-earlier');
      await old.put('/api/meetings/offline-shell', new Response('<div id="app" data-user-id="local:earlier"></div>'));
    });
    await page.reload();
    await until(() => page.evaluate(async () => !(await (await (await caches.open('realminute-offline-earlier'))
      .match('/api/meetings/offline-shell'))?.text() ?? '').includes('data-user-id')),
    'an earlier saved screen still names its account', 10000);
    await page.evaluate(() => caches.delete('realminute-offline-earlier'));
    await page.locator('[data-record-start]').waitFor();
    step('a screen saved by an earlier version loses its account name');

    flag('upstream-502', true);
    await shellAt(page, '/', '502 at /');
    await shellAt(page, '/meetings', '502 at /meetings');
    flag('upstream-502', false);
    step('502 reload opens the offline screen');

    await offline(true);
    await shellAt(page, '/', 'offline at /');
    step('offline first address opens the offline screen');

    await offline(false);
    await page.getByText('서버에 다시 연결됐습니다', { exact: false }).waitFor({ timeout: 30000 });
    await offline(true);
    await shellAt(page, '/', 'offline again at /');
    step('the saved screen says when the server is back');

    await page.locator('[data-record-start]').click();
    await until(async () => (await stored(page)).chunks >= 3, 'no audio kept');
    await page.getByRole('button', { name: '마치기', exact: true }).first().click();
    await page.getByRole('dialog', { name: '녹음을 마칠까요?' }).getByRole('button', { name: '마치기', exact: true }).click();
    const kept = await until(async () => {
      const now = await stored(page);
      return now.jobs[0] === 'chunks' && now;
    }, 'finish was not kept');
    // Leave the page while still offline: closing a tab drops the emulation before its retry timers die.
    await page.goto('about:blank');
    await page.close();

    await offline(false);
    page = await ctx.newPage();
    const sent = [];
    page.on('request', (request) => {
      if (/\/api\/meetings\/(start|chunk|stop|upload)/.test(request.url())) sent.push(request.url());
    });
    await page.goto(origin + '/test-login?as=other&next=/meetings');
    await page.getByText('다른 계정의 녹음이 남아 있', { exact: false }).waitFor({ timeout: 10000 });
    await delay(2000);
    assert.deepEqual(sent, []);
    assert.equal(await save(page).count(), 0);
    assert.deepEqual(serverSessions(), [], JSON.stringify({ sent }));
    assert.deepEqual(await stored(page), kept);
    step('another account neither sends nor sees the recording');

    await page.getByRole('button', { name: '계정 메뉴' }).click();
    await page.getByRole('menuitem', { name: '로그아웃' }).click();
    await page.waitForURL(origin + '/signed-out', { timeout: 10000 });
    assert.deepEqual(await stored(page), kept);
    assert.equal(await page.evaluate(() => localStorage.getItem('realminute:device-recording-principal')), null);
    assert.equal(await shellNamesAccount(page), false);
    step('logout succeeds with a kept recording and forgets the account');

    await page.goto(origin + '/test-login?next=/');
    await until(async () => (await stored(page)).jobs.length === 0, 'owner login did not upload', 60000);
    assert.equal((await stored(page)).chunks, 0);
    const [sid, ...extra] = serverSessions();
    assert.deepEqual(extra, []);
    const reply = await ctx.request.get(origin + '/api/meetings/session?device_receipts=1&verify=1&id=' + sid);
    const proof = await reply.json();
    assert.equal(proof.complete, true);
    assert.equal(Object.keys(proof.receipts).length, kept.chunks);
    step('the recording account uploads it once, complete');

    await page.goto(origin + '/meetings');
    await page.locator('[data-record-start]').waitFor();
    let releaseCheck;
    const heldCheck = new Promise((resolve) => { releaseCheck = resolve; });
    const authSession = origin + '/auth/session';
    await ctx.route(authSession, async (route) => {
      await heldCheck;
      await route.fulfill({ status: 401, json: { ok: false } });
    });
    sent.length = 0;
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await page.locator('#session-end:modal').getByText('로그인을 확인하고 있습니다.').waitFor({ timeout: 10000 });
    assert.deepEqual(sent, []);
    await ctx.clearCookies();
    releaseCheck();
    await page.waitForURL(origin + '/signed-out', { timeout: 10000 });
    await ctx.unroute(authSession);
    assert.equal(await page.locator('[data-record-start]').count(), 0);
    assert.deepEqual(sent, []);
    assert.deepEqual(await stored(page), { jobs: [], chunks: 0 });
    step('session checking covers the recording screen and a signed-out page cannot start recording');

    const recordTemporary = async () => {
      await page.goto(origin + '/test-login?next=/meetings');
      await page.locator('[data-record-start]').waitFor();
      await until(() => prepared(page), 'offline screen not prepared', 10000);
      await page.getByRole('button', { name: '계정 메뉴' }).click();
      await page.getByRole('menuitem', { name: '로그아웃' }).click();
      await page.waitForURL(origin + '/signed-out', { timeout: 10000 });
      await offline(true);
      await shellAt(page, '/', 'signed out and offline at /');
      const { chunks: earlier } = await stored(page);
      await page.locator('[data-record-start]').click();
      await page.getByText('아이디를 입력한 뒤 녹음하세요', { exact: false }).first().waitFor();
      assert.equal((await stored(page)).chunks, earlier);
      assert.equal(await page.locator('input[type=password]').count(), 0);
      assert.equal(await page.evaluate(() => localStorage.getItem('realminute:device-recording-principal')), null);
      await page.getByLabel('아이디').fill('other@example.com');
      await page.locator('[data-record-start]').click();
      await until(async () => (await stored(page)).chunks >= earlier + 3, 'no temporary audio kept');
      await page.getByRole('button', { name: '마치기', exact: true }).first().click();
      await page.getByRole('dialog', { name: '녹음을 마칠까요?' }).getByRole('button', { name: '마치기', exact: true }).click();
      await page.getByText('임시 녹음을 이 기기에 보관했습니다', { exact: false }).first().waitFor();
      assert.equal(await save(page).count(), 0, 'a temporary recording cannot be exported');
      const temporary = await stored(page);
      await page.goto('about:blank');
      await offline(false);
      return temporary;
    };
    const claim = () => page.getByText('내 녹음인가요', { exact: false });
    const before = serverSessions().length;

    const declined = await recordTemporary();
    await page.goto(origin + '/test-login?next=/meetings');
    await page.getByText('다른 계정의 녹음이 남아 있', { exact: false }).waitFor({ timeout: 10000 });
    assert.equal(await claim().count(), 0, 'only the typed account is asked');
    assert.equal(await save(page).count(), 0);
    await page.goto(origin + '/test-login?as=other&next=/meetings');
    await claim().waitFor({ timeout: 10000 });
    await page.getByRole('button', { name: '아니요', exact: true }).click();
    await claim().waitFor({ state: 'hidden' });
    await page.reload();
    await page.getByText('다른 계정의 녹음이 남아 있', { exact: false }).waitFor({ timeout: 10000 });
    assert.equal(await claim().count(), 0);
    assert.deepEqual(await stored(page), declined);
    assert.equal(serverSessions().length, before);
    step('a declined temporary recording stays on the device, unsent');

    await recordTemporary();
    await page.goto(origin + '/test-login?as=other&next=/meetings');
    await page.getByRole('button', { name: '내 녹음입니다', exact: true }).click();
    await until(async () => (await stored(page)).jobs.length === declined.jobs.length, 'claimed recording did not upload', 60000);
    assert.deepEqual(await stored(page), declined);
    assert.equal(serverSessions().length, before + 1);
    const claimed = serverSessions().at(-1);
    assert.equal(JSON.parse(fs.readFileSync(path.join(root, 'recordings', claimed, 'metadata.json'))).owner, 'other@example.com');
    step('the typed account claims its temporary recording and uploads it once');

    await page.close();
    const phone = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const app = await phone.newContext({ serviceWorkers: 'block' });
    try {
      await app.addInitScript(() => {
        window.webkit = { messageHandlers: { realminuteNative: { postMessage(body) {
          const payload = body.action === 'getCapabilities'
            ? { ok: true, features: ['offlineStart'], serverOrigin: location.origin }
            : { ok: true };
          if (body.action === 'saveOfflineShell') window.savedShell = body.html;
          setTimeout(() => window.dispatchEvent(new CustomEvent('realminute-native-reply', { detail: { id: body.id, payload } })));
        } } } };
      });
      const screen = await app.newPage();
      await screen.goto(origin + '/test-login?next=/meetings');
      const handle = await screen.waitForFunction(() => window.savedShell, null, { timeout: 15000 });
      const html = await handle.jsonValue();
      assert.ok(!html.includes('data-user-id'));
      const blocked = [];
      screen.on('console', (message) => { if (/Content Security Policy/.test(message.text()) && /script/.test(message.text())) blocked.push(message.text()); });
      await app.route('**/*', (route) => route.request().isNavigationRequest()
        ? route.fulfill({ contentType: 'text/html; charset=utf-8', body: html }) : route.abort());
      await screen.goto(origin + '/');
      await screen.locator('[data-record-start]').waitFor({ timeout: 15000 });
      await screen.getByText('오프라인', { exact: false }).first().waitFor();
      assert.deepEqual(blocked, []);
    } finally {
      await phone.close();
    }
    step('the document handed to the app opens the offline screen by itself');
  } finally {
    await ctx?.close();
    const exited = once(host, 'exit');
    host.kill('SIGTERM');
    await exited;
    fs.rmSync(root, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

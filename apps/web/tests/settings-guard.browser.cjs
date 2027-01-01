const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const ROLES = {
  admin: 'data-features="app-header accounts wiki" data-onboarding="1" data-admin="1" data-auth-mode="local"',
  member: 'data-features="app-header accounts wiki" data-auth-mode="local" data-personal-key="1"',
  guest: 'data-features="app-header accounts wiki" data-auth-mode="local" data-guest="1"',
  offline: 'data-features="app-header accounts wiki" data-offline="1" data-device-offline="1"',
  portal: 'data-features="wiki"',
};

const shell = (attrs) => `<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" ${attrs}></div><script type="module" src="/meetings-app.js"></script></html>`;

async function visit(browser, role) {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const reads = [];
  const errors = [];
  let signedIn = true;
  try {
    await meetingWorld().install(context);
    await context.route(`${ORIGIN}/**`, async (route) => {
      const req = route.request();
      const p = new URL(req.url()).pathname;
      if (p === '/logout') {
        signedIn = false;
        return route.fulfill({ status: 303, headers: { location: '/signed-out' } });
      }
      if (p === '/signed-out' || (!signedIn && (p === '/' || p === '/meetings'))) {
        return route.fulfill({ contentType: 'text/plain', body: 'signed out' });
      }
      if (p === '/') return route.fulfill({ contentType: 'text/html', body: shell(`${ROLES[role]} data-logout-csrf="example"`) });
      if (p === '/api/onboarding') return route.fulfill({ json: { ok: true, onboarding: { step: 3, completed_at: '2030-01-01', skipped_steps: [], display_name: '', org_name: '', ai: { transcription: { mode: 'local' } }, authoring_consent: { provider: 'gemini', auto: false } }, has_meetings: true, storage: { dir: '/demo', free_bytes: 1, can_change: true }, sends_audio: false } });
      if (p === '/api/my-key') return route.fulfill({ json: { ok: true, supported: true, stored: false } });
      if (p === '/api/wiki-folder' || p === '/api/database') {
        if (req.method() === 'GET') reads.push(p);
        if (role === 'offline') return route.abort('internetdisconnected');
        if (role !== 'admin') return route.fulfill({ status: 403, json: { ok: false, error: '이 PC의 관리자만 바꿀 수 있습니다.' } });
        return route.fulfill({ json: p === '/api/database' ? { ok: true, supported: true, stored: false, send_to: '' } : { ok: true, dir: '/demo/saved' } });
      }
      return route.fallback();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    page.on('pageerror', (err) => errors.push(err.message));
    await page.goto(`${ORIGIN}/#past-example-finished-1`);
    const button = (name) => page.getByRole('button', { name, exact: true });
    if (role === 'portal') {
      await button('세부 설정').click();
      await button('녹음 설정').click();
      await page.locator('#rec-date').waitFor();
      assert.equal(await button('환경설정').count(), 0, 'no duplicated gear in the portal');
      assert.deepEqual(errors, []);
      return;
    }
    await button('환경설정').click();
    const sheet = page.getByRole('dialog', { name: '환경설정' });
    await sheet.waitFor();
    await sheet.getByRole('radio', { name: '자료·연결' }).click();
    await page.waitForTimeout(420);
    const body = await sheet.innerText();
    if (role !== 'admin') {
      assert.deepEqual(reads, [], `${role} must not query hidden admin settings`);
      assert.doesNotMatch(body, /이 PC의 관리자만 바꿀 수 있습니다|인터넷 연결이 끊겼습니다/);
    } else {
      assert.deepEqual(reads, ['/api/wiki-folder', '/api/database']);
    }
    await sheet.getByRole('radio', { name: '계정' }).click();
    await page.waitForTimeout(150);
    assert.deepEqual(reads, role === 'admin' ? ['/api/wiki-folder', '/api/database'] : [], `${role} account tab stays clean`);
    assert.deepEqual(errors, []);
    console.log(role, 'reads', reads);
  } finally {
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  let failures = 0;
  try {
    for (const role of ['portal', 'member', 'guest', 'offline', 'admin']) {
      try { await visit(browser, role); } catch (e) { console.error(role, e.message); failures++; }
    }
  } finally {
    await browser.close();
  }
  process.exitCode = failures ? 1 : 0;
})();

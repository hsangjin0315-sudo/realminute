const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const { memoStore } = require('./memo-wire.cjs');
const { readInfo, applyCas } = require('./info-wire.cjs');

const origin = 'https://realminute.example';
const sid = 'example-meeting';
const dist = process.env.RM_WEB_DIST ?? path.resolve(__dirname, '../dist');
const page = `<html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-user-id="id-alice" data-user-email="alice@example.com" data-logout-csrf="c" data-features="app-header accounts upload-90mb review"></div><script type="module" src="/meetings-app.js"></script></html>`;

async function world(browser, options = {}) {
  const context = await browser.newContext(options);
  const session = { session_id: sid, title: 'Example weekly', venue: '', agenda: '', status: 'completed', status_bucket: 'active', note_revision: 'r1' };
  const other = { ...session, session_id: 'example-other', title: 'Example other' };
  const record = { session, participants: '' };
  const store = memoStore([{ id: 'm1', text: 'First example line' }, { id: 'm2', text: 'Second example line' }]);
  const state = { down: false, signedIn: true };
  await context.route('**/*', (route) => {
    const { pathname: at, searchParams } = new URL(route.request().url());
    const asked = [...searchParams.values()].includes('example-other') ? 'example-other' : sid;
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
    if (at === '/logout') { state.signedIn = false; return route.fulfill({ contentType: 'text/html', body: 'signed out' }); }
    if (at === '/' || at === '/meetings') return route.fulfill({ contentType: 'text/html', body: state.signedIn ? page : 'sign in' });
    if (at.startsWith('/meetings-app.')) return route.fulfill({ contentType: at.endsWith('js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(dist, at)) });
    if (!state.signedIn) return json({ ok: false }, 401);
    if (at.endsWith('/device-profile')) return json({ ok: true, principal: 'a'.repeat(64) });
    if (at.endsWith('/memo')) {
      if (state.down) return route.abort();
      const body = route.request().postDataJSON();
      return json(body.info_cas ? applyCas(record, body) : store.post(body).data);
    }
    if (at.endsWith('/inputs')) return json({ ok: true, session_id: asked, memo_blocks: store.blocks(), ...store.read(), ...readInfo(record) });
    if (at.endsWith('/sessions')) return json({ ok: true, sessions: [session, other], total: 2 });
    if (at.endsWith('/session')) return json({ ok: true, session: asked === sid ? session : other });
    return json({ ok: true, projects: [], versions: [], messages: [], audiences: [] });
  });
  const open = async () => {
    const tab = await context.newPage();
    await tab.goto(`${origin}/#past-${sid}`);
    await tab.locator('textarea[data-block="m1"]').waitFor();
    await tab.waitForTimeout(700);
    return tab;
  };
  return { context, state, open };
}

const line = (tab, id) => tab.locator(`textarea[data-block="${id}"]`);
const type = async (tab, id, text) => { await line(tab, id).fill(text); await tab.waitForTimeout(700); };
async function signOut(tab) {
  await tab.bringToFront();
  await tab.getByRole('button', { name: '계정 메뉴' }).click();
  await tab.getByRole('menuitem', { name: '로그아웃' }).click();
  await tab.waitForTimeout(2500);
  return (await tab.locator('body').innerText()) === 'signed out';
}

const holds = async (tab, why) => {
  await tab.bringToFront();
  await tab.getByRole('button', { name: '계정 메뉴' }).click();
  await tab.getByRole('menuitem', { name: '로그아웃' }).click();
  await tab.getByText('편집과 저장을 마친 뒤 로그아웃하세요.').first().waitFor({ timeout: 5000 }).catch(() => assert.fail(why));
};

const scenes = {
  async 'an unsaved line in the open meeting holds the sign-out until the server takes it'(browser) {
    const { state, open } = await world(browser);
    const tab = await open();
    state.down = true;
    await type(tab, 'm1', 'Typed while the server was down');

    await holds(tab, 'signed out over an unsaved line');
    assert.equal(await line(tab, 'm1').inputValue(), 'Typed while the server was down');

    state.down = false;
    await tab.waitForTimeout(9000);
    assert.equal(await signOut(tab), true, 'still held after the line was saved');
  },
  async 'two offline tabs with unsaved lines hold the sign-out and keep both'(browser) {
    for (const [mine, theirs] of [['m1', 'm1'], ['m1', 'm2']]) {
      for (const olderFirst of [true, false]) {
        const { state, open } = await world(browser);
        const [one, two] = [await open(), await open()];
        state.down = true;
        const edits = [() => type(two, theirs, 'Typed in tab two'), () => type(one, mine, 'Typed in tab one')];
        for (const edit of olderFirst ? edits : edits.reverse()) await edit();

        await holds(one, 'signed out over an unsaved line');
        assert.equal(await line(one, mine).inputValue(), 'Typed in tab one');
        assert.equal(await line(two, theirs).inputValue(), 'Typed in tab two');
      }
    }
  },
  async 'leaving the meeting with the server down lets the sign-out go on and keeps the line'(browser) {
    const { state, open } = await world(browser, { userAgent: 'Example Electron/45.0.0' });
    const tab = await open();
    state.down = true;
    await type(tab, 'm1', 'Typed before leaving the meeting');
    await holds(tab, 'signed out over an unsaved line');
    await tab.evaluate(() => { location.hash = '#past-example-other'; });
    await tab.waitForFunction(() => document.querySelector('textarea[data-block="m1"]')?.value === 'First example line');

    assert.equal(await signOut(tab), true, 'held after the meeting was left');
    const kept = await tab.evaluate(() => Object.values({ ...localStorage }).join());

    assert.match(kept, /Typed before leaving the meeting/);
  },
  async 'what one person searched for is not shown after the desktop sign-out'(browser) {
    const { open } = await world(browser);
    const tab = await open();
    await tab.evaluate(() => { location.hash = '#past'; });
    const box = tab.getByRole('searchbox').first();
    await box.fill('Example search words');
    await tab.waitForTimeout(1000);
    await tab.reload();
    assert.equal(await box.inputValue(), 'Example search words', 'the window did not hold the search');

    assert.equal(await tab.evaluate(() => window.realminuteKeepAccountText()), true);
    await tab.goto(`${origin}/`);
    await box.waitFor();
    await tab.waitForTimeout(700);

    assert.equal(await box.inputValue(), '');
  },
  async 'a desktop sign-out leaves nothing of nobody before the sign-out request'(browser) {
    const { open } = await world(browser, { userAgent: 'Example Electron/45.0.0' });
    const tab = await open();
    await tab.evaluate(() => {
      localStorage.setItem('example-unowned', 'x');
      localStorage.setItem('rmh:memo-kept:example-meeting:id-alice', '[]');
      sessionStorage.setItem('example-unowned', 'x');
    });

    assert.equal(await signOut(tab), true);
    const left = await tab.evaluate(() => [localStorage.getItem('example-unowned'), sessionStorage.getItem('example-unowned'), localStorage.getItem('rmh:memo-kept:example-meeting:id-alice')]);

    assert.deepEqual(left, [null, null, '[]']);
  },
  async 'staying after the logo is pressed over an unsaved memo keeps the page usable'(browser) {
    const { state, open } = await world(browser);
    const tab = await open();
    let asked = 0;
    tab.on('dialog', (dialog) => { asked++; void dialog.dismiss(); });
    state.down = true;
    await type(tab, 'm1', 'Typed before pressing the logo');
    await tab.locator('header a[href="/meetings"]').click({ noWaitAfter: true });
    await tab.waitForTimeout(1000);

    assert.equal(asked, 1);
    assert.equal(await tab.locator('.rm-loading').count(), 0, 'the loading cover stayed over the page');
    await line(tab, 'm1').click({ timeout: 2000 });
    assert.equal(await line(tab, 'm1').inputValue(), 'Typed before pressing the logo');
  },
};

(async () => {
  const browser = await chromium.launch();
  const results = await Promise.all(Object.entries(scenes).map(async ([name, scene]) => {
    try { await scene(browser); console.log(`ok ${name}`); return true; } catch (error) { console.error(`FAILED ${name}\n${error.message}`); return false; }
  }));
  await browser.close();
  if (results.includes(false)) process.exit(1);
})();

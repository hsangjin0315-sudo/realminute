const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, shownSid, ORIGIN } = require('./meeting-world.cjs');

const SID = 'example-finished-1';
const TITLE = 'Example finished meeting A';
const QUERY = '예제 + % & =';

async function restored(page, address) {
  await page.locator('#main[data-view="detail"]').waitFor();
  await page.waitForFunction(({ sid, title }) =>
    document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') === sid
    && document.querySelector('#note-title')?.value === title,
  { sid: SID, title: TITLE });
  assert.equal(await shownSid(page), SID);
  assert.equal(await page.locator('#note-title').inputValue(), TITLE);
  assert.equal(page.url(), address);
}

async function shownList(page, address, query) {
  await page.locator('#main[data-view="list"]').waitFor();
  await page.getByRole('button', { name: new RegExp(TITLE) }).first().waitFor();
  assert.equal(await page.getByRole('searchbox').inputValue(), query);
  assert.equal(await page.getByLabel('정렬').inputValue(), query ? 'date_asc' : 'date_desc');
  assert.equal(page.url(), address);
}

async function restoredList(page, address, query, open) {
  const detailPaths = [];
  const record = (request) => {
    const url = new URL(request.url());
    if (url.pathname === '/api/meetings/session') detailPaths.push(url.search);
  };
  page.on('request', record);
  try {
    const [listResponse] = await Promise.all([
      page.waitForResponse((response) => new URL(response.url()).pathname === '/api/meetings/sessions'),
      open(),
    ]);
    const filters = new URL(listResponse.url()).searchParams;
    assert.equal(filters.get('q'), query);
    assert.equal(filters.get('sort'), query ? 'date_asc' : 'date_desc');
    await shownList(page, address, query);
    await page.evaluate(() => new Promise((resolve) => requestIdleCallback(() => resolve(), { timeout: 2500 })));
    assert.equal(await shownSid(page), null);
    assert.deepEqual(detailPaths, []);
  } finally {
    page.off('request', record);
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    for (const { width, listView } of [
      { width: 1280, listView: false },
      { width: 1280, listView: true },
      { width: 390, listView: false },
      { width: 390, listView: true },
    ]) {
      const name = `${width}px ${listView ? 'list' : 'detail'}`;
      const world = meetingWorld();
      const errors = [];
      const query = listView && width === 390 ? QUERY : '';
      const context = await browser.newContext({ viewport: { width: listView ? 390 : width, height: 900 }, hasTouch: width < 1024 });
      let sharedContext;
      try {
        await world.install(context);
        const page = await context.newPage();
        page.on('pageerror', (error) => errors.push(error.message));
        await page.goto(`${ORIGIN}/?source=example`);
        if (query) {
          await page.getByRole('searchbox').fill(query);
          await page.getByLabel('정렬').selectOption('date_asc');
        }
        await page.getByRole('button', { name: new RegExp(TITLE) }).first().click();
        await page.waitForFunction((sid) => location.hash === `#past-${sid}`, SID);
        await page.locator('#note-title:enabled:focus').waitFor();
        const detailAddress = page.url();
        assert.equal(world.prepared(), null);
        assert.equal(await page.evaluate(() => localStorage.getItem('ax-meetings-local-note')), null);

        if (listView) {
          const listHash = query ? `#past?${new URLSearchParams({ q: query, sort: 'date_asc' })}` : '#past';
          const listAddress = `${ORIGIN}/?source=example${listHash}`;
          await page.goBack();
          await shownList(page, listAddress, query);
          await page.goForward();
          await restored(page, detailAddress);
          await page.getByRole('button', { name: '목록으로', exact: true }).click();
          await shownList(page, listAddress, query);
          await page.goBack();
          await restored(page, detailAddress);
          await page.goForward();
          await shownList(page, listAddress, query);
          await page.setViewportSize({ width, height: 900 });
        }
        assert.equal(await page.locator('#main').getAttribute('data-view'), listView ? 'list' : 'detail');
        assert.equal(await page.locator('#panel-note').isVisible(), width >= 1024 || !listView);
        const address = page.url();
        const historyLength = await page.evaluate(() => history.length);
        const skip = page.getByRole('link', { name: '노트로 건너뛰기', exact: true });
        await skip.focus();
        await skip.press('Enter');
        await page.locator('#panel-note:focus').waitFor();
        assert.equal(await page.locator('#panel-note').isVisible(), true, name);
        assert.equal(page.url(), address, `${name}: skipping preserves the meeting address`);
        assert.equal(await page.evaluate(() => history.length), historyLength, `${name}: skipping adds no history entry`);
        assert.equal(await page.locator('#main').getAttribute('data-view'), width < 1024 ? 'detail' : listView ? 'list' : 'detail');

        if (listView) await restoredList(page, address, query, () => page.reload());
        else {
          await page.reload();
          await restored(page, address);
        }

        sharedContext = await browser.newContext({ viewport: { width, height: 900 }, hasTouch: width < 1024 });
        await world.install(sharedContext);
        const shared = await sharedContext.newPage();
        shared.on('pageerror', (error) => errors.push(error.message));
        await shared.goto(detailAddress);
        await restored(shared, detailAddress);
        if (listView) {
          const sharedList = await sharedContext.newPage();
          sharedList.on('pageerror', (error) => errors.push(error.message));
          await restoredList(sharedList, address, query, () => sharedList.goto(address));
        }
        assert.deepEqual(errors, [], name);
        console.log(`PASS note-skip-address-925: ${name} keeps focus, address, reload and sharing`);
      } finally {
        if (sharedContext) await sharedContext.close();
        await context.close();
      }
    }
    const desktop = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await desktop.addInitScript(() => {
      localStorage.setItem('ax-meetings-local-note', JSON.stringify({ info: { title: 'Example local draft' } }));
    });
    await meetingWorld().install(desktop);
    const draft = await desktop.newPage();
    await draft.goto(ORIGIN);
    await draft.waitForFunction(() => document.querySelector('#note-title')?.value === 'Example local draft');
    const draftHistoryLength = await draft.evaluate(() => history.length);
    await draft.getByRole('button', { name: new RegExp(TITLE) }).first().click();
    await restored(draft, `${ORIGIN}/#past-${SID}`);
    assert.equal(await draft.evaluate(() => history.length), draftHistoryLength);
    await desktop.close();
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

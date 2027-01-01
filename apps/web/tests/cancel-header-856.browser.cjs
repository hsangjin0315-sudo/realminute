const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const LONG_TITLE = `긴 회의명 ${'녹음-취소-확인 '.repeat(12)}`.slice(0, 190);
const LONG_MEMO = Array.from({ length: 80 }, (_, i) => `합성 메모 줄 ${i} 녹음 내용을 길게 적어 둡니다`).join('\n');

async function barTop(page) {
  return page.evaluate(() => {
    const bar = document.querySelector('[data-note-toolbar]');
    if (!bar) return NaN;
    const top = Number.parseFloat(getComputedStyle(bar).top);
    return Number.isFinite(top) ? top : NaN;
  });
}

async function rect(page, selector) {
  return page.evaluate((sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height };
  }, selector);
}

async function noHorizontalOverflow(page, width) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  assert.ok(overflow <= 1, `no horizontal overflow (excess ${overflow}px at ${width}px)`);
}

async function waitForDiscarded(world, sid, timeoutMs = 15000) {
  const start = Date.now();
  for (;;) {
    const s = world.sessions.get(sid);
    if (s && (s.status === 'deleted' || s.status_bucket === 'deleted')) return s;
    if (Date.now() - start > timeoutMs) throw new Error(`timed out waiting for ${sid} to be discarded`);
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}

async function startRecording(page, world) {
  await page.goto(`${ORIGIN}/`);
  await page.getByRole('button', { name: '새 회의', exact: true }).click();
  await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
  await page.getByRole('region', { name: '선택한 회의 노트' }).getByText('녹음 중', { exact: true }).first().waitFor({ timeout: 15000 });
  const sid = world.prepared()?.session_id;
  assert.ok(sid, 'recording meeting exists');
  return sid;
}

function finishedRoutes(world, html, segments) {
  return (route) => {
    const p = new URL(route.request().url()).pathname;
    const json = (data) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) });
    if (p.endsWith('/versions')) return json({ ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending' }] } });
    if (p.endsWith('/html')) return json({ ok: true, version: 1, html });
    if (p.endsWith('/minutes')) return json({ ok: true, version: 1, minutes: '# 합성 회의' });
    if (p.endsWith('/chat')) return json({ ok: true, messages: [], stage: 'review_pending' });
    if (p.endsWith('/transcript/segments')) return json({ ok: true, segments, count: segments.length, total: segments.length, next_offset: null });
    return world.http(route);
  };
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const mobile = await browser.newContext({ viewport: { width: 390, height: 844 }, permissions: ['microphone'] });
    const world = meetingWorld();
    await world.install(mobile);
    const page = await mobile.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    const recording = await startRecording(page, world);
    await page.getByRole('button', { name: primaryFinish }).waitFor({ timeout: 10000 });
    const toolbar = page.locator('[data-note-toolbar]');
    const cancelHeader = toolbar.getByRole('button', { name: '녹음 취소', exact: true });
    await cancelHeader.waitFor({ timeout: 10000 });
    assert.equal(await toolbar.getByRole('button', { name: '더 보기', exact: true }).count(), 0);
    assert.equal(await page.getByRole('button', { name: '취소', exact: true }).count(), 0);
    assert.equal(await page.getByRole('button', { name: '녹음 취소하기', exact: true }).count(), 0, 'dock trash is gone');
    assert.ok(await page.locator('[data-note-toolbar]').count() > 0, 'sticky toolbar exists');
    const mobileOffset = await page.evaluate(() => getComputedStyle(document.querySelector('[data-note-view]')).getPropertyValue('--note-toolbar-h'));
    assert.equal(mobileOffset.trim(), '4rem', `mobile toolbar offset is 4rem (${mobileOffset.trim()})`);

    await page.fill('#note-title', LONG_TITLE);
    assert.equal(await page.inputValue('#note-title'), LONG_TITLE, 'long title stays editable');
    const memoCount = await page.locator('[data-memo-scope="past"] textarea').count();
    assert.ok(memoCount > 0, 'recording note has an editable memo');
    await page.locator('[data-memo-scope="past"] textarea').first().fill(LONG_MEMO);
    const tall = await page.evaluate(() => document.body.scrollHeight > window.innerHeight + 400);
    assert.ok(tall, `real memo makes the note scrollable`);
    await noHorizontalOverflow(page, 390);
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await page.waitForTimeout(400);
    const top = await barTop(page);
    assert.ok(Number.isFinite(top), 'toolbar top is measurable');
    const bar = await rect(page, '[data-note-toolbar]');
    assert.ok(bar, 'toolbar rect readable after scroll');
    assert.ok(Math.abs(bar.top - top) <= 3, `toolbar sticks at app top (${bar.top}px vs ${top}px)`);
    const titleBox = await page.locator('[data-note-toolbar] #note-title').boundingBox();
    assert.ok(titleBox && titleBox.width > 20, `title stays inside the stuck toolbar (${titleBox?.width}px)`);
    assert.ok(titleBox.y >= -2 && titleBox.y + titleBox.height <= 846, 'title stays in the 390px viewport');
    for (const name of [primaryFinish, '녹음 취소']) {
      const box = await toolbar.getByRole('button', { name, exact: true }).first().boundingBox();
      assert.ok(box, `${name} has a box while stuck`);
      assert.ok(box.y >= -2 && box.y + box.height <= 846, `${name} stays in the 390px viewport`);
      assert.ok(box.height >= 43, `${name} keeps a touch height`);
    }
    await cancelHeader.click();
    await page.getByText('녹음을 취소할까요?', { exact: true }).waitFor({ timeout: 5000 });
    await page.getByRole('button', { name: '계속 녹음', exact: true }).click();
    await page.waitForTimeout(400);
    assert.ok((await page.getByText('녹음 중', { exact: true }).count()) > 0, 'continuing keeps the recording');
    assert.equal(world.sessions.get(recording)?.status, 'recording', 'server session still recording after continue');

    await cancelHeader.click();
    await page.getByText('녹음을 취소할까요?', { exact: true }).waitFor({ timeout: 5000 });
    await page.getByRole('dialog').getByRole('button', { name: '녹음 취소', exact: true }).click();
    const discarded = await waitForDiscarded(world, recording);
    assert.ok(discarded, 'confirmed cancellation discards the session');
    await page.waitForTimeout(600);
    assert.equal(await page.getByRole('button', { name: '녹음 취소하기', exact: true }).count(), 0, 'no dock trash after discard');
    assert.deepEqual(errors, []);
    await mobile.close();

    const segments = Array.from({ length: 20 }, (_, i) => ({ speaker: 'spk_1', start_sec: i, end_sec: i + 1, text: `합성 녹취 줄 ${i}` }));
    const html = `<h1>합성 회의</h1>${Array.from({ length: 40 }, (_, i) => `<p>합성 단락 ${i} 회의록 본문입니다.</p>`).join('')}`;
    for (const width of [390, 768]) {
      const ctx = await browser.newContext({ viewport: { width, height: 844 }, colorScheme: 'dark', permissions: ['microphone'] });
      const world2 = meetingWorld();
      for (const s of world2.sessions.values()) {
        if (s.title === 'Example finished meeting A') Object.assign(s, {
          status: 'completed', review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1],
          info_changes: [{ id: 'synthetic-title-change', field: 'title', before: 'Synthetic previous title', after: s.title, by: 'ai', version: 1, state: 'applied' }],
        });
      }
      await ctx.route('**/*', finishedRoutes(world2, html, segments));
      await ctx.route('**/api/meetings/info/undo', (route) => route.fulfill({
        status: 503, contentType: 'application/json', body: JSON.stringify({ ok: false, error: '합성 되돌리기 실패' }),
      }));
      await ctx.routeWebSocket('**/api/meetings/ws**', (ws) => world2.socket(ws));
      const finished = await ctx.newPage();
      const darkErrors = [];
      finished.on('pageerror', (error) => darkErrors.push(error.message));
      await finished.goto(`${ORIGIN}/`);
      await finished.getByRole('button', { name: /Example finished meeting A/ }).first().click();
      await finished.waitForFunction(() => (document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') || '').startsWith('example-finished-'), null, { timeout: 10000 });
      await finished.locator('[data-note-toolbar]').first().waitFor({ state: 'attached', timeout: 10000 })
        .catch((error) => { throw new Error(`finished note has a toolbar at ${width}px`, { cause: error }); });
      assert.equal(await finished.evaluate(() => window.matchMedia('(prefers-color-scheme: dark)').matches), true, 'dark scheme applies');
      await finished.getByRole('radiogroup', { name: '보기 전환' }).first().waitFor({ timeout: 15000 });
      await finished.getByRole('radio', { name: '녹취' }).click();
      await finished.getByText('합성 녹취 줄 0', { exact: true }).waitFor({ timeout: 10000 });
      await finished.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      await finished.waitForTimeout(400);
      const toolbarBox = await rect(finished, '[data-note-toolbar]');
      const tabsBox = await finished.evaluate(() => {
        const el = document.querySelector('[aria-label="보기 전환"]')?.closest('div.sticky');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { top: r.top, bottom: r.bottom };
      });
      assert.ok(toolbarBox && tabsBox, `toolbar and tabs measurable at ${width}px`);
      assert.ok(Math.abs(tabsBox.top - toolbarBox.bottom) <= 2, `tabs sit below the toolbar at ${width}px (${toolbarBox.bottom}px vs ${tabsBox.top}px)`);
      const panelBox = await rect(finished, '#mtg-workspace-past > div.sticky');
      assert.ok(panelBox, `side panel measurable at ${width}px`);
      assert.ok(panelBox.top >= tabsBox.bottom - 3, `panel does not hide under the tabs at ${width}px (${panelBox.top}px vs ${tabsBox.bottom}px)`);
      await finished.getByTestId('info-undo-title').click();
      const undoError = finished.locator('[data-note-toolbar] [role="alert"]');
      await undoError.getByText(/합성 되돌리기 실패/).waitFor();
      const errorBox = await undoError.boundingBox();
      const undoBox = await finished.getByTestId('info-undo-title').boundingBox();
      const titleBox = await finished.locator('#note-title').boundingBox();
      assert.ok(errorBox && errorBox.y >= toolbarBox.bottom - 1 && errorBox.y + errorBox.height <= 844,
        `undo error is fully visible below the toolbar at ${width}px`);
      for (const [name, box] of [['title', titleBox], ['undo', undoBox]]) {
        assert.ok(box && box.y >= toolbarBox.top && box.y + box.height <= toolbarBox.bottom,
          `${name} stays fully inside the toolbar after undo failure at ${width}px`);
      }
      const lineBox = await finished.getByText('합성 녹취 줄 0', { exact: true }).boundingBox();
      assert.ok(lineBox, `transcript content available at ${width}px`);
      await noHorizontalOverflow(finished, width);
      assert.deepEqual(darkErrors, []);
      await ctx.close();
    }

    const wide = await browser.newContext({ viewport: { width: 1280, height: 800 }, permissions: ['microphone'] });
    const world3 = meetingWorld();
    await world3.install(wide);
    const desktop = await wide.newPage();
    const wideErrors = [];
    desktop.on('pageerror', (error) => wideErrors.push(error.message));
    const desktopRec = await startRecording(desktop, world3);
    assert.ok(desktopRec, 'desktop recording exists');
    await desktop.getByRole('button', { name: primaryFinish }).waitFor({ timeout: 10000 });
    assert.equal(await desktop.getByRole('button', { name: '취소', exact: true }).count(), 0);
    const desktopPos = await desktop.evaluate(() => {
      const el = document.querySelector('[data-note-toolbar]');
      return el ? getComputedStyle(el).position : 'missing';
    });
    assert.equal(desktopPos, 'static', `desktop toolbar is static (${desktopPos})`);
    const desktopOffset = await desktop.evaluate(() => getComputedStyle(document.querySelector('[data-note-view]')).getPropertyValue('--note-toolbar-h'));
    assert.equal(desktopOffset.trim(), '0px', `desktop toolbar offset is zero (${desktopOffset.trim()})`);
    assert.equal(await desktop.getByRole('button', { name: '녹음 취소하기', exact: true }).count(), 0, 'desktop has no dock trash');
    await desktop.locator('[data-note-toolbar]').getByRole('button', { name: '녹음 취소', exact: true }).click();
    await desktop.getByText('녹음을 취소할까요?', { exact: true }).waitFor({ timeout: 5000 });
    await desktop.getByRole('button', { name: '계속 녹음', exact: true }).click();
    await desktop.waitForTimeout(400);
    assert.equal(world3.sessions.get(desktopRec)?.status, 'recording', 'desktop continue keeps the recording');
    assert.deepEqual(wideErrors, []);
    await wide.close();

    const local = await browser.newContext({ viewport: { width: 390, height: 844 }, permissions: ['microphone'] });
    await local.addInitScript(() => {
      try {
        localStorage.setItem('ax-meetings-local-note', JSON.stringify({
          info: { title: `긴 로컬 회의명 ${'로컬-확인 '.repeat(15)}`.slice(0, 120), projectValue: '', projectEtc: '', venue: '', agenda: '', meetingPurpose: 'auto', authorModel: 'spark', participantsText: '' },
          blocks: [{ id: 'b1', text: Array.from({ length: 60 }, (_, i) => `합성 로컬 메모 줄 ${i}`).join('\n'), clockTs: null, audioSec: null, source: null, updatedTs: null }],
          sent: null,
        }));
      } catch {}
    });
    const world4 = meetingWorld({ finished: [] });
    await world4.install(local);
    const note = await local.newPage();
    const localErrors = [];
    note.on('pageerror', (error) => localErrors.push(error.message));
    await note.goto(`${ORIGIN}/`);
    await note.waitForFunction(() => document.querySelector('[data-note-view]') !== null, null, { timeout: 10000 });
    assert.equal(await note.evaluate(() => document.querySelector('[data-note-view]')?.getAttribute('data-note-view')), 'local', 'local note opens');
    assert.ok(await note.locator('[data-note-toolbar]').count() > 0, 'local note has a toolbar');
    assert.ok(await note.locator('[data-note-toolbar] #note-title').count() > 0, 'local title lives in the toolbar');
    await note.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await note.waitForTimeout(400);
    const localTop = await barTop(note);
    const localBar = await rect(note, '[data-note-toolbar]');
    assert.ok(localBar && Number.isFinite(localTop), 'local toolbar measurable after scroll');
    assert.ok(Math.abs(localBar.top - localTop) <= 3, `local toolbar sticks (${localBar.top}px vs ${localTop}px)`);
    await noHorizontalOverflow(note, 390);
    await local.setOffline(true);
    await note.reload();
    await note.waitForFunction(() => document.querySelector('[data-note-view]') !== null, null, { timeout: 15000 });
    assert.equal(await note.evaluate(() => document.querySelector('[data-note-view]')?.getAttribute('data-note-view')), 'local', 'offline reload keeps the local note');
    assert.ok(await note.locator('[data-note-toolbar] #note-title').count() > 0, 'offline toolbar keeps the title');
    assert.deepEqual(localErrors, []);
    await local.close();

    console.log('PASS cancel-header-856: 390px sticky toolbar with finish and direct cancellation, continue keeps recording, confirm discards, no dock trash, dark finished tabs/panel at 390px and 768px, desktop recording static toolbar with continue, local note with offline reload');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });

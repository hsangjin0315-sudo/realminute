const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, shownSid, ORIGIN } = require('./meeting-world.cjs');

const A = 'example-finished-1';
const B = 'example-finished-2';
const TITLE_A = 'Example finished meeting A';
const TITLE_B = 'Example finished meeting B';

async function observeOpenings(context) {
  await context.addInitScript(() => {
    const audit = window.noteOpeningAudit = { headings: [], focus: [], attempts: [], blockTitle: false };
    const snapshot = (target) => {
      const note = document.querySelector('[data-note-view]');
      return {
        sid: note?.getAttribute('data-note-sid') ?? null,
        kind: note?.getAttribute('data-note-view') ?? null,
        id: target.id,
        value: target.value ?? '',
        disabled: !!target.disabled,
        visible: target.getClientRects().length > 0,
      };
    };
    new MutationObserver((records) => {
      for (const record of records) {
        for (const node of [...record.addedNodes, ...record.removedNodes]) {
          if (!(node instanceof Element)) continue;
          if (node.matches('h1')) audit.headings.push(node.textContent);
          for (const heading of node.querySelectorAll('h1')) audit.headings.push(heading.textContent);
        }
      }
    }).observe(document, { childList: true, subtree: true });
    document.addEventListener('focusin', (event) => {
      if (event.target.id === 'note-title' || event.target.id === 'panel-note') audit.focus.push(snapshot(event.target));
    });
    const focus = HTMLElement.prototype.focus;
    HTMLElement.prototype.focus = function (...args) {
      if (this.id === 'note-title') {
        audit.attempts.push(snapshot(this));
        if (audit.blockTitle) return;
      }
      return focus.apply(this, args);
    };
  });
}

async function inputGates(context, world) {
  const gates = new Map();
  const inflight = new Set();
  await context.route('**/api/meetings/inputs?*', (route) => {
    const response = (async () => {
      const sid = new URL(route.request().url()).searchParams.get('session_id');
      const gate = gates.get(sid);
      if (gate) await gate.ready;
      await world.http(route);
    })();
    inflight.add(response);
    return response.finally(() => inflight.delete(response));
  });
  return {
    hold(sid) {
      let release;
      const ready = new Promise((resolve) => { release = resolve; });
      gates.set(sid, { ready, release });
      return () => { gates.delete(sid); release(); };
    },
    async releaseAll() {
      for (const gate of gates.values()) gate.release();
      gates.clear();
      await Promise.all([...inflight]);
    },
  };
}

async function activate(locator) {
  await locator.focus();
  await locator.press('Enter');
}

function row(page, title) {
  return page.getByRole('button', { name: new RegExp(title), includeHidden: true }).first();
}

async function list(page, width) {
  if (width < 1024) {
    await activate(page.getByRole('button', { name: '목록으로', exact: true }).first());
    await page.locator('#main[data-view="list"]').waitFor();
  }
}

async function focusedTitle(page, sid, title) {
  await page.locator('#note-title:enabled:focus').waitFor();
  assert.deepEqual(await page.evaluate(() => {
    const active = document.activeElement;
    const note = active.closest('[data-note-view]');
    return { id: active.id, value: active.value, sid: note?.getAttribute('data-note-sid') ?? null, visible: active.getClientRects().length > 0 };
  }), { id: 'note-title', value: title, sid, visible: true });
  assert.equal(await shownSid(page), sid);
  assert.equal(await page.locator('#panel-note').isVisible(), true);
  if (sid) assert.equal(await row(page, title).getAttribute('aria-current'), 'true');
}

async function noPrematurePanelFocus(page) {
  assert.deepEqual(await page.evaluate(() => window.noteOpeningAudit.focus.filter((entry) => entry.id === 'panel-note')), []);
}

async function openingLifecycle(browser, width) {
  const world = meetingWorld();
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  let gates;
  try {
    await world.install(context);
    await observeOpenings(context);
    gates = await inputGates(context, world);
    await context.route('**/api/meetings/start', (route) => route.fulfill({ status: 503, json: { ok: false, error: 'Example preparation unavailable' } }));
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.clock.install();
    const releaseA = gates.hold(A);
    await page.goto(ORIGIN);
    assert.equal(await page.locator('#note-title').count(), 0);
    assert.equal(await page.locator('p[role="status"][aria-live="polite"]').first().textContent(), '');
    await activate(row(page, TITLE_A));
    await page.locator('#note-title:disabled').waitFor();
    assert.equal(await shownSid(page), A);
    assert.equal(await row(page, TITLE_A).getAttribute('aria-current'), 'true');
    await page.clock.runFor(1200);
    await noPrematurePanelFocus(page);
    releaseA();
    await focusedTitle(page, A, TITLE_A);
    assert.ok(await page.evaluate((title) => window.noteOpeningAudit.headings.includes(title), TITLE_A));
    await page.locator('p[role="status"]').filter({ hasText: `「${TITLE_A}」 회의 노트를 열었습니다.` }).waitFor();

    await list(page, width);
    const releaseB = gates.hold(B);
    await activate(row(page, TITLE_B));
    await page.locator('#note-title:disabled').waitFor();
    assert.equal(await shownSid(page), B);
    await noPrematurePanelFocus(page);
    releaseB();
    await focusedTitle(page, B, TITLE_B);
    assert.ok(await page.evaluate((title) => window.noteOpeningAudit.headings.includes(title), TITLE_B));

    await list(page, width);
    await page.evaluate(() => { window.noteOpeningAudit.blockTitle = true; });
    await activate(page.getByRole('button', { name: '새 회의', exact: true }));
    await page.locator('[data-note-view="local"] #note-title:enabled').waitFor();
    assert.equal(await page.locator('#note-title').inputValue(), '');
    await page.clock.runFor(100);
    assert.equal(await page.evaluate(() => document.activeElement.id === 'note-title'), false);
    assert.ok(await page.evaluate(() => window.noteOpeningAudit.attempts.some((entry) => entry.kind === 'local' && entry.value === '')));
    assert.ok(await page.evaluate(() => window.noteOpeningAudit.attempts.filter((entry) => entry.kind === 'local').every((entry) => entry.value === '' && !entry.disabled && entry.visible)));
    await page.evaluate(() => { window.noteOpeningAudit.blockTitle = false; });
    await page.clock.runFor(100);
    await focusedTitle(page, null, '');
    await page.locator('p[role="status"]').filter({ hasText: '새 회의 노트를 열었습니다.' }).waitFor();
    await noPrematurePanelFocus(page);

    await list(page, width);
    const releaseOld = gates.hold(A);
    await activate(row(page, TITLE_A));
    await page.locator('#note-title:disabled').waitFor();
    await list(page, width);
    await activate(row(page, TITLE_B));
    await focusedTitle(page, B, TITLE_B);
    const skip = page.getByRole('link', { name: '노트로 건너뛰기', exact: true });
    await skip.focus();
    releaseOld();
    await page.clock.runFor(10500);
    assert.equal(await shownSid(page), B);
    assert.equal(await skip.evaluate((el) => document.activeElement === el), true);

    await list(page, width);
    await page.evaluate(() => { window.noteOpeningAudit.blockTitle = true; });
    await activate(page.getByRole('button', { name: '새 회의', exact: true }));
    await page.locator('[data-note-view="local"] #note-title:enabled').waitFor();
    await page.clock.runFor(100);
    await list(page, width);
    const releaseWinner = gates.hold(B);
    await activate(row(page, TITLE_B));
    await page.locator('#note-title:disabled').waitFor();
    await page.evaluate(() => { window.noteOpeningAudit.blockTitle = false; });
    releaseWinner();
    await focusedTitle(page, B, TITLE_B);
    await skip.focus();
    await page.clock.runFor(10500);
    assert.equal(await shownSid(page), B);
    assert.equal(await row(page, TITLE_B).getAttribute('aria-current'), 'true');
    assert.equal(await skip.evaluate((el) => document.activeElement === el), true);
    assert.deepEqual(errors, []);
    console.log(`PASS note-opening-readiness-925: ${width}px cold, switch, local, focus confirmation and cancellation`);
  } finally {
    await gates?.releaseAll();
    await context.close();
  }
}

async function panelFallback(browser, width, readOnly) {
  const world = meetingWorld();
  if (readOnly) world.sessions.get(A).status_bucket = 'deleted';
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  let gates;
  try {
    await world.install(context);
    gates = await inputGates(context, world);
    gates.hold(A);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.clock.install();
    await page.goto(`${ORIGIN}/#past-${A}`);
    if (readOnly) {
      await page.locator('#panel-note h1').filter({ hasText: TITLE_A }).waitFor();
      assert.equal(await page.locator('#note-title').count(), 0);
    } else {
      await page.locator('#note-title:disabled').waitFor();
      assert.equal(await page.evaluate(() => document.activeElement.id === 'panel-note'), false);
      await page.clock.runFor(10500);
    }
    await page.locator('#panel-note:focus').waitFor();
    assert.equal(await page.locator('#panel-note').isVisible(), true);
    assert.equal(await page.evaluate(() => document.activeElement === document.querySelector('#panel-note')), true);
    assert.equal(await shownSid(page), A);
    assert.deepEqual(errors, []);
    console.log(`PASS note-opening-readiness-925: ${width}px ${readOnly ? 'read-only' : 'bounded disabled-title'} panel fallback`);
  } finally {
    await gates?.releaseAll();
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    for (const width of [1280, 390]) {
      await openingLifecycle(browser, width);
      await panelFallback(browser, width, false);
      await panelFallback(browser, width, true);
    }
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

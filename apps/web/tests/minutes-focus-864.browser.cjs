const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const FIRST = 'example-finished-1';
const SECOND = 'example-finished-2';

async function open(browser, { width = 1280, missingMic = false } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  await context.addInitScript(({ missingMic }) => {
    const state = { responses: 0, focuses: 0, repairs: new Map(), polls: new Map() };
    window.minutesFocus864 = state;
    let nextTimer = 0;
    const schedule = window.setTimeout.bind(window);
    const cancel = window.clearTimeout.bind(window);
    window.setTimeout = (fn, delay, ...args) => {
      if (delay !== 50 && delay !== 500) return schedule(fn, delay, ...args);
      const id = --nextTimer;
      (delay === 50 ? state.repairs : state.polls).set(id, () => fn(...args));
      return id;
    };
    window.clearTimeout = (id) => {
      state.repairs.delete(id);
      state.polls.delete(id);
      cancel(id);
    };
    state.drain = () => {
      const pending = [...state.repairs.values()];
      state.repairs.clear();
      for (const run of pending) run();
    };
    document.addEventListener('focusin', (event) => {
      if (event.target.matches('section[aria-label="진행 상황"]')) state.focuses++;
    });
    const fetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const response = await fetch(...args);
      if (new URL(String(args[0]), location.href).pathname === '/api/meetings/transcribe') {
        await response.clone().text();
        requestAnimationFrame(() => requestAnimationFrame(() => { state.responses++; }));
      }
      return response;
    };
    if (missingMic) navigator.mediaDevices.getUserMedia = async () => { throw new DOMException('Example missing microphone', 'NotFoundError'); };
  }, { missingMic });
  const world = meetingWorld();
  const waiters = [];
  const jobs = new Map();
  const submissions = [];
  const errors = [];
  let connected;
  const connection = new Promise((resolve) => { connected = resolve; });
  const socket = world.socket.bind(world);
  world.socket = (ws) => { socket(ws); connected(); };
  const page = await context.newPage();
  page.on('pageerror', (error) => errors.push(error.message));
  await world.install(context);
  await context.route('**/api/meetings/**', async (route) => {
    const url = new URL(route.request().url());
    const p = url.pathname;
    const json = (data, status = 200) => route.fulfill({ status, json: data });
    if (p.endsWith('/transcribe')) {
      const body = route.request().postDataJSON();
      submissions.push(body);
      const sid = body.session_id;
      let release;
      const held = new Promise((resolve) => { release = resolve; });
      const notify = waiters.shift();
      assert.ok(notify, 'every synthetic request has a waiting scenario');
      notify({ async reply(data, status = 202) {
        const delivered = await page.evaluate(() => window.minutesFocus864.responses + 1);
        if (data.job_id) jobs.set(data.job_id, sid);
        release({ data, status });
        await page.waitForFunction((count) => window.minutesFocus864.responses >= count, delivered);
      } });
      const response = await held;
      return json(response.data, response.status);
    }
    if (p.endsWith('/versions')) return json({ ok: true, index: { current_version: null, versions: [] } });
    if (p.endsWith('/html') || p.endsWith('/minutes')) return json({ ok: false, error: '작성된 회의록이 아직 없습니다.' }, 404);
    if (p.endsWith('/transcript/segments')) return json({ ok: true, segments: [], next_offset: null });
    if (p.endsWith('/job')) {
      const sid = jobs.get(url.searchParams.get('job_id'));
      return json({ ok: true, job: { session_id: sid, stage: world.sessions.get(sid)?.review_stage || 'queued' } });
    }
    return route.fallback();
  });
  await page.goto(`${ORIGIN}/`);
  await connection;
  const card = page.getByRole('region', { name: '진행 상황', exact: true });
  const make = page.getByRole('button', { name: /^(회의록 만들기|다시 작성)$/ });
  async function select(sid) {
    await page.getByRole('button', { name: new RegExp(world.sessions.get(sid).title) }).first().click();
    await page.locator(`[data-note-sid="${sid}"]`).waitFor();
    await page.waitForFunction((title) => document.querySelector('#note-title')?.value === title, world.sessions.get(sid).title);
  }
  async function start(control = make) {
    const request = new Promise((resolve) => { waiters.push(resolve); });
    await control.focus();
    await control.press('Enter');
    return request;
  }
  async function publish(sid = FIRST, stage = 'queued') {
    const session = { ...world.sessions.get(sid), review_stage: stage, transcribe_status: 'transcribing' };
    world.sessions.set(sid, session);
    world.announce(session);
    await card.waitFor();
    await make.waitFor({ state: 'detached' });
  }
  async function body() {
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.evaluate(() => document.activeElement.blur());
    assert.equal(await page.evaluate(() => document.activeElement === document.body), true);
  }
  async function focused() {
    await page.locator('section[aria-label="진행 상황"]:focus').waitFor();
    assert.equal(await card.evaluate((el) => document.activeElement === el), true);
  }
  async function drain() {
    await page.evaluate(() => window.minutesFocus864.drain());
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  return { context, page, world, errors, card, make, select, start, publish, body, focused, drain, submissions };
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  async function check(name, run, options) {
    const view = await open(browser, options);
    try {
      if (!options?.missingMic) await view.select(FIRST);
      await run(view);
      assert.deepEqual(view.errors, [], name);
      console.log(`PASS minutes-focus-864: ${name}`);
    } finally {
      await view.context.close();
    }
  }
  try {
    await check('live progress mounts before HTTP acceptance and receives focus once', async (v) => {
      const request = await v.start();
      await v.publish();
      const mounted = await v.card.elementHandle();
      await v.body();
      await request.reply({ ok: true, job_id: 'example-live-first' });
      await v.focused();
      assert.equal(await v.card.evaluate((el, original) => el === original, mounted), true);
      await v.card.getByText('접수됨 · 순서 대기', { exact: true }).waitFor();
      await v.card.locator('[data-notice-description]').filter({ hasText: /^앞선 작업이 끝나면 바로 시작합니다\.$/ }).waitFor();
      await v.card.getByRole('status').filter({ hasText: '접수됨 · 순서 대기' }).filter({ hasText: '앞선 작업이 끝나면 바로 시작합니다.' }).waitFor();
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 1);
      await v.body();
      await v.publish(FIRST, 'authoring');
      await v.page.evaluate(() => {
        const polls = [...window.minutesFocus864.polls.values()];
        window.minutesFocus864.polls.clear();
        for (const poll of polls) poll();
      });
      await v.card.locator('li[aria-current="step"]').filter({ hasText: '작성·검토' }).waitFor();
      await v.drain();
      assert.equal(await v.page.evaluate(() => document.activeElement === document.body), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 1);
    });

    await check('HTTP acceptance waits for a later progress mount', async (v) => {
      const request = await v.start();
      await v.body();
      await request.reply({ ok: true, job_id: 'example-accept-first' });
      assert.equal(await v.card.count(), 0);
      await v.body();
      await v.publish();
      await v.focused();
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 1);
    });

    await check('focus moved elsewhere before acceptance stays there', async (v) => {
      const request = await v.start();
      await v.publish();
      const elsewhere = v.page.getByRole('button', { name: '더 보기', exact: true }).first();
      await elsewhere.focus();
      await request.reply({ ok: true, job_id: 'example-moved' });
      await v.drain();
      assert.equal(await elsewhere.evaluate((el) => document.activeElement === el), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
    });

    await check('a rejected request keeps its error and returns focus to the minutes button', async (v) => {
      const request = await v.start();
      await v.body();
      await request.reply({ ok: false, error: 'Example transcribe denied' }, 500);
      await v.page.getByText(/다시 작성을 시작하지 못했습니다: Example transcribe denied/).waitFor();
      await v.drain();
      await v.page.locator('[data-make-minutes]:focus').waitFor();
      const again = v.page.getByRole('alert').filter({ hasText: 'Example transcribe denied' }).getByRole('button', { name: '다시 시도', exact: true });
      assert.equal(await again.isEnabled(), true);
      assert.equal(await again.evaluate((el) => document.activeElement === el), true);
      assert.equal(await v.card.count(), 0);
    });

    await check('a different meeting cannot receive a handoff published before mount', async (v) => {
      const request = await v.start();
      await v.body();
      await request.reply({ ok: true, job_id: 'example-other-card' });
      assert.equal(await v.card.count(), 0);
      await v.select(SECOND);
      await v.publish(SECOND);
      await v.body();
      await v.drain();
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
      await v.select(FIRST);
      await v.body();
      await v.publish();
      await v.drain();
      assert.equal(await v.page.evaluate(() => document.activeElement === document.body), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
    });

    await check('consuming the handoff leaves its pending retry alive', async (v) => {
      const request = await v.start();
      await v.publish();
      await v.card.evaluate((el) => { el.disabled = true; });
      await v.body();
      await request.reply({ ok: true, job_id: 'example-pending' });
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 1);
      await v.card.evaluate((el) => { el.disabled = false; });
      await v.drain();
      await v.focused();
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 0);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 1);
    });

    await check('moving focus during a pending card retry stops the repair', async (v) => {
      const request = await v.start();
      await v.publish();
      await v.card.evaluate((el) => { el.disabled = true; });
      await v.body();
      await request.reply({ ok: true, job_id: 'example-pending-moved' });
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 1);
      const elsewhere = v.page.getByRole('button', { name: '더 보기', exact: true }).first();
      await elsewhere.focus();
      await v.card.evaluate((el) => { el.disabled = false; });
      await v.drain();
      assert.equal(await elsewhere.evaluate((el) => document.activeElement === el), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 0);
    });

    for (const reopen of [false, true]) {
      await check(`late acceptance after navigation${reopen ? ' and same-meeting reopening' : ''} is ignored`, async (v) => {
        const request = await v.start();
        await v.publish();
        await v.select(SECOND);
        await v.publish(SECOND);
        if (reopen) await v.select(FIRST);
        await v.card.waitFor();
        const replacement = await v.card.elementHandle();
        await v.body();
        await request.reply({ ok: true, job_id: `example-navigation-${reopen}` });
        await v.drain();
        assert.equal(await v.card.evaluate((el, original) => el === original, replacement), true);
        assert.equal(await v.page.evaluate(() => document.activeElement === document.body), true);
        assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
      });
    }

    await check('unmount cancels a consumed retry even after reopening the same meeting', async (v) => {
      const request = await v.start();
      await v.publish();
      const oldCard = await v.card.elementHandle();
      await oldCard.evaluate((el) => { el.disabled = true; });
      await v.body();
      await request.reply({ ok: true, job_id: 'example-unmount' });
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 1);
      await v.select(SECOND);
      await v.make.waitFor();
      assert.equal(await oldCard.evaluate((el) => el.isConnected), false);
      await v.publish(SECOND);
      await v.select(FIRST);
      await v.card.waitFor();
      assert.equal(await oldCard.evaluate((el) => el.isConnected), false);
      await oldCard.evaluate((el) => { el.disabled = false; });
      await v.body();
      await v.drain();
      assert.equal(await v.page.evaluate(() => document.activeElement === document.body), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 0);
    });

    await check('a running request blocks another job and menu focus survives a pending repair', async (v) => {
      const request = await v.start();
      const session = v.world.sessions.get(FIRST);
      session.rebuild_recommendations = {
        can_retranscribe: true, can_rewrite: false,
        speech_language_changed: false, transcript_changed: false, meeting_info_changed: false,
      };
      await v.publish();
      const mounted = await v.card.elementHandle();
      await mounted.evaluate((el) => { el.disabled = true; });
      await v.body();
      await request.reply({ ok: true, job_id: 'example-retry-pending' });
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.repairs.size), 1);

      const menu = v.page.getByRole('button', { name: '더 보기', exact: true }).first();
      await menu.focus();
      await menu.press('Enter');
      const transcribe = v.page.getByRole('menuitem', { name: '녹취록 다시 전사', exact: true });
      assert.equal(await transcribe.isDisabled(), true);
      await v.page.keyboard.press('Escape');
      await v.page.getByRole('menu').waitFor({ state: 'detached' });
      await menu.and(v.page.locator(':focus')).waitFor();
      await mounted.evaluate((el) => { el.disabled = false; });
      await v.drain();
      assert.equal(await menu.evaluate((el) => document.activeElement === el), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 0);
      assert.equal(await v.card.evaluate((el, original) => el === original, mounted), true);
      assert.equal(v.submissions.length, 1);
    });

    await check('a newer accepted request keeps its handoff when the old response arrives', async (v) => {
      const first = await v.start();
      await v.select(SECOND);
      await v.select(FIRST);
      const second = await v.start();
      await v.publish();
      await v.body();
      await second.reply({ ok: true, job_id: 'example-response-new' });
      await v.focused();
      await v.body();
      await first.reply({ ok: true, job_id: 'example-response-old' });
      await v.drain();
      assert.equal(await v.page.evaluate(() => document.activeElement === document.body), true);
      assert.equal(await v.page.evaluate(() => window.minutesFocus864.focuses), 1);
    });

    for (const width of [1280, 390]) {
      await check(`missing microphone preserves the start button at width ${width}`, async (v) => {
        await v.page.getByRole('button', { name: '새 회의', exact: true }).first().click();
        await v.page.locator('[data-note-sid] #note-title:enabled:focus').waitFor();
        const start = v.page.getByRole('button', { name: '녹음 시작', exact: true });
        await start.focus();
        await start.press('Enter');
        await v.page.getByText(/마이크를 찾지 못했습니다/).first().waitFor();
        await v.page.locator('[data-record-start]:not([disabled])').waitFor();
        await v.drain();
        await v.page.locator('[data-record-start]:focus').waitFor();
        assert.equal(await start.evaluate((el) => document.activeElement === el), true);
      }, { width, missingMic: true });
    }
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

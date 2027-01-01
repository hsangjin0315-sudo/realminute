const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { memoStore } = require('./memo-wire.cjs');
const { chromium } = require('playwright');
const { applyCas, compose, readInfo } = require('./info-wire.cjs');

const ORIGIN = 'https://typing-lock.realminute.example';
const sid = 'demo-typing-lock';
const session = { session_id: sid, title: 'Demo weekly', venue: 'Room 3', agenda: 'Budget review', status: 'completed', status_bucket: 'active', note_revision: 'r1' };
const record = { session, participants: 'Example Org: Kim' };
const memos = memoStore([]);
const COLOR = { A: 1, B: 2 };
const screens = {};
let serverScreen = 3;
let hold = null;
const OFF_WAIT_CAP_MS = 1000 + 3000;

const identity = (name) => ({ screen: `screen-${name}`, who: `who-${name}`, name: `Example ${name}`, color: COLOR[name] });
const people = () => Object.entries(screens).filter(([, s]) => s.ws)
  .map(([name, s]) => ({ ...identity(name), sid: s.focus.sid, field: s.focus.field }));
const presence = () => ({ online: [], editing: {}, people: people() });
const sendTo = (s, msg) => s.ws?.send(JSON.stringify(msg));
const broadcastPresence = () => { for (const s of Object.values(screens)) sendTo(s, { t: 'presence', presence: presence() }); };

function relayTyping(from, msg) {
  for (const [name, s] of Object.entries(screens)) {
    if (name !== from && s.ws && s.focus.sid === msg.sid) sendTo(s, { t: 'typing', sid: msg.sid, field: msg.field, on: msg.on, ...identity(from) });
  }
}

async function openScreen(browser, name) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const screen = (screens[name] = { ws: null, focus: { sid: '', field: '' }, typing: [], loads: 0, errors: [], page, context });
  page.on('pageerror', (error) => screen.errors.push(error.message));
  page.on('load', () => { screen.loads++; });
  await context.route('**/*', async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(__dirname, '../dist', p.slice(1))) });
    const json = (data) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    if (p.endsWith('/inputs')) {
      if (url.searchParams.get('part') === 'info') {
        if (screen.beforeInfoReply) await screen.beforeInfoReply();
        return json({ ok: true, ...readInfo(record) });
      }
      if (url.searchParams.get('part') === 'memo') return json({ ok: true, ...memos.read() });
      return json({ ok: true, memo_blocks: memos.blocks(), ...memos.read(), ...readInfo(record) });
    }
    if (p.endsWith('/memo') && request.method() === 'POST') {
      const body = request.postDataJSON();
      if (body.memo_lines) {
        const out = memos.post(body);
        for (const event of memos.takeEvents()) for (const s of Object.values(screens)) sendTo(s, { ...event, sid });
        return json(out.data, out.status);
      }
      if (!body.info_cas) return json({ ok: true });
      if (hold?.name === name && Object.hasOwn(body.info_cas, hold.unit)) { const held = hold; hold = null; held.arrived(); await held.release; }
      const saved = applyCas(record, body);
      for (const s of Object.values(screens)) sendTo(s, { t: 'session', session: { ...session, info_rev: saved.info_rev } });
      return json(saved);
    }
    if (p.endsWith('/sessions')) return json({ ok: true, sessions: [{ ...session }], total: 1 });
    if (p.endsWith('/session')) return json({ ok: true, session: { ...session } });
    if (p.endsWith('/profile-options')) return json({ ok: true, audiences: [], short_confirm_sec: 60 });
    if (p.endsWith('/projects')) return json({ ok: true, projects: [] });
    if (p.endsWith('/versions')) return json({ ok: true, versions: [], current_version: null });
    if (p.endsWith('/chat')) return json({ ok: true, messages: [] });
    return json({ ok: true });
  });
  await context.routeWebSocket('**/api/meetings/ws**', (ws) => {
    screen.ws = ws;
    screen.focus = { sid: '', field: '' };
    let typingOn = null;
    ws.onMessage((raw) => {
      const msg = JSON.parse(String(raw));
      if (msg.t === 'focus') { screen.focus = { sid: msg.sid, field: msg.field }; broadcastPresence(); }
      else if (msg.t === 'typing') {
        screen.typing.push({ at: performance.now(), ...msg });
        screen.observeTyping?.(msg);
        typingOn = msg.on ? msg : null;
        relayTyping(name, msg);
      }
    });
    ws.onClose(() => {
      if (screen.ws !== ws) return;
      if (typingOn) relayTyping(name, { ...typingOn, on: false });
      screen.ws = null;
      broadcastPresence();
    });
    ws.send(JSON.stringify({ t: 'hello', me: { id: `${name}@example.com`, ...identity(name) }, sessions: [], presence: presence(), screen: serverScreen }));
    broadcastPresence();
  });
  await page.addInitScript(() => {
    window.outboxTx = (mode, fn) => new Promise((resolve, reject) => {
      const open = indexedDB.open('enp-minute-outbox', 1);
      open.onupgradeneeded = () => { open.result.createObjectStore('chunks', { keyPath: ['sid', 'seq'] }); open.result.createObjectStore('jobs', { keyPath: 'key' }); };
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const tx = open.result.transaction(['jobs', 'chunks'], mode);
        fn(tx.objectStore('jobs'), tx.objectStore('chunks'));
        tx.oncomplete = () => { open.result.close(); resolve(); };
        tx.onerror = () => reject(tx.error);
      };
    });
  });
  if (name === 'B') await page.addInitScript((sid) => {
    window.WebSocket = class extends WebSocket {
      constructor(...args) {
        super(...args);
        this.addEventListener('message', ({ data }) => {
          if (!window.agendaProbe) return;
          const m = JSON.parse(data);
          if (m.t === 'typing' && m.sid === sid && m.screen === 'screen-A' && m.field === 'info:agenda') {
            window.agendaProbe.record('B received', { on: m.on });
          }
        });
      }
    };
  }, sid);
  await page.goto(`${ORIGIN}/#past-${sid}`);
  await page.locator('#note-venue:enabled').waitFor();
  return screen;
}

const typingTag = (page, field) => page.locator(`[data-presence="${field}"] > span[aria-hidden]`).filter({ hasText: '입력 중' });
const readOnly = (page, id) => page.locator(id).evaluate((el) => el.readOnly);
const anyTypingText = (page) => page.evaluate(() => [...document.querySelectorAll('[data-presence]')].some((el) => el.textContent.includes('입력 중')));
const waitUntil = async (fn, ms, label) => {
  const end = performance.now() + ms;
  while (performance.now() < end) { if (await fn()) return; await new Promise((r) => setTimeout(r, 25)); }
  assert.fail(label);
};

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const a = await openScreen(browser, 'A');
    const b = await openScreen(browser, 'B');

    await a.page.locator('#note-venue').click();
    await a.page.keyboard.press('End');
    await a.page.keyboard.press('ArrowLeft');
    await a.page.locator('#note-agenda').click();
    await a.page.locator('#note-project').selectOption('__etc__');
    await a.page.locator('#note-project').selectOption('');
    await a.page.locator('#note-venue').click();
    await a.page.waitForTimeout(1200);
    assert.deepEqual(a.typing, [], 'focus, clicks, arrow keys and a choice box send no typing signal');
    assert.equal(await anyTypingText(b.page), false, 'focus without typing shows no indicator');
    assert.equal(await readOnly(b.page, '#note-venue'), false);
    console.log('focus and choice boxes without typing send nothing: passed');

    await a.page.keyboard.press('End');
    await a.page.locator('#note-venue').evaluate((el) => {
      el.addEventListener('input', (event) => {
        window.venueInputAt = performance.timeOrigin + event.timeStamp;
      }, { once: true, capture: true });
    });
    await b.page.evaluate(() => {
      const observer = new MutationObserver(() => {
        const tag = document.querySelector('[data-presence="info:venue"] > span[aria-hidden]');
        if (!tag?.textContent.includes('Example A 입력 중') || !tag.checkVisibility({ visibilityProperty: true })) return;
        const rect = tag.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        window.venueIndicatorAt = performance.timeOrigin + performance.now();
        observer.disconnect();
      });
      observer.observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true });
    });
    const started = performance.now();
    const typingA = a.page.keyboard.type(' annex hall north wing', { delay: 150 });
    typingA.catch(() => {});
    await b.page.waitForFunction(() => window.venueIndicatorAt !== undefined);
    const observedByRunnerMs = performance.now() - started;
    const [inputAt, visibleAt] = await Promise.all([
      a.page.evaluate(() => window.venueInputAt), b.page.evaluate(() => window.venueIndicatorAt),
    ]);
    const browserVisibleMs = visibleAt - inputAt;
    console.log('venue indicator timing', { inputAt, visibleAt, browserVisibleMs, observedByRunnerMs, runnerElapsedMs: performance.now() - started });
    assert.ok(browserVisibleMs >= 0 && browserVisibleMs < 1000, 'the indicator shows within a second');
    assert.equal(await readOnly(b.page, '#note-venue'), true, 'the box another screen types in is read-only');
    await b.page.locator('#note-venue').click();
    const before = await b.page.locator('#note-venue').inputValue();
    await b.page.keyboard.type('Z');
    assert.ok(!(await b.page.locator('#note-venue').inputValue()).includes('Z'), 'a locked box takes no keystroke');
    assert.equal(before.includes('Z'), false);
    assert.equal(await b.page.evaluate(() => document.activeElement?.id), 'note-venue', 'the locked box keeps focus');
    assert.equal(await b.page.locator('#note-venue').getAttribute('aria-readonly'), 'true');
    assert.equal(await b.page.locator('#note-venue').getAttribute('aria-describedby'), 'typing-hint-info-venue');
    await b.page.locator('#typing-hint-info-venue').filter({ hasText: 'Example A님이 입력 중입니다. 잠시 뒤 입력할 수 있습니다.' }).waitFor({ state: 'visible' });
    await b.page.locator('#note-agenda').click();
    await b.page.keyboard.press('End');
    await b.page.keyboard.type(' ok');
    assert.ok((await b.page.locator('#note-agenda').inputValue()).endsWith(' ok'), 'another box still takes input');
    await b.page.locator('textarea[data-block]').first().click();
    await b.page.keyboard.type('memo line');
    assert.ok((await b.page.locator('textarea[data-block]').first().inputValue()).includes('memo line'), 'the memo still takes input');
    assert.ok(performance.now() - started < 3000, 'the checks ran while A was still typing');
    await typingA;
    const stopped = performance.now();
    await waitUntil(async () => !(await readOnly(b.page, '#note-venue')), 1600, `the lock releases within 1.6 s of the last keystroke: ${JSON.stringify(a.typing.slice(-3).map((m) => [m.at - stopped, m.on]))}`);
    const released = performance.now() - stopped;
    assert.equal(await typingTag(b.page, 'info:venue').count(), 0, 'the indicator goes with the lock');
    const ons = a.typing.filter((m) => m.on && m.field === 'info:venue');
    assert.ok(ons.length >= 3, `steady typing refreshes the signal (${ons.length} on messages)`);
    assert.deepEqual(a.typing.at(-1), { ...a.typing.at(-1), field: 'info:venue', on: false, sid });
    console.log(`A types in venue, B sees it, cannot start there, other boxes and memo work, lock released after ${released} ms: passed`);

    await b.page.locator('#note-venue').click();
    await b.page.keyboard.press('End');
    let bLocked = null;
    let typingB = true;
    const typedAt = performance.now();
    const sentBefore = b.typing.length;
    const watching = (async () => {
      while (typingB) { if (!bLocked && await readOnly(b.page, '#note-venue')) bLocked = performance.now() - typedAt; await new Promise((r) => setTimeout(r, 30)); }
    })();
    const done = b.page.keyboard.type(' 0123456789', { delay: 150 }).finally(() => { typingB = false; });
    await waitUntil(async () => b.typing.slice(sentBefore).some((m) => m.on && m.field === 'info:venue'), 3000, 'B starts typing');
    const injected = [];
    while (typingB) {
      sendTo(screens.B, { t: 'typing', sid, field: 'info:venue', on: true, ...identity('A') });
      injected.push(performance.now());
      await new Promise((r) => setTimeout(r, 400));
    }
    await done;
    await watching;
    assert.ok(injected.length >= 2);
    assert.equal(bLocked, null, `a screen already typing is never made read-only: locked at ${bLocked} ms, B sent ${JSON.stringify(b.typing.slice(sentBefore).map((m) => [m.at - typedAt, m.on]))}, injected ${JSON.stringify(injected.map((t) => t - typedAt))}`);
    assert.ok((await b.page.locator('#note-venue').inputValue()).endsWith(' 0123456789'), 'every keystroke of the screen already typing landed');
    sendTo(screens.B, { t: 'typing', sid, field: 'info:venue', on: false, ...identity('A') });
    console.log('B typing first is not interrupted when A starts in the same box: passed');

    await a.page.locator('#note-venue').click();
    await a.page.keyboard.press('End');
    await a.page.keyboard.type(' [p1', { delay: 100 });
    await a.page.waitForTimeout(1300);
    await waitUntil(async () => !(await readOnly(b.page, '#note-venue')), 1000, 'B may start once A paused');
    await b.page.locator('#note-venue').click();
    await b.page.keyboard.press('Home');
    const bTyping = b.page.keyboard.type('B-', { delay: 150 });
    bTyping.catch(() => {});
    await typingTag(a.page, 'info:venue').filter({ hasText: 'Example B 입력 중' }).waitFor({ timeout: 1000 });
    assert.equal(await readOnly(a.page, '#note-venue'), false, 'a screen that typed in the box since focusing it is not locked after a pause');
    await a.page.keyboard.type('23]', { delay: 120 });
    await bTyping;
    assert.ok((await a.page.locator('#note-venue').inputValue()).includes('[p123]'), 'every key A typed after the pause landed');
    await a.page.locator('#note-agenda').click();
    await waitUntil(async () => !(await anyTypingText(a.page)) && !(await anyTypingText(b.page)), 4000, 'both signals end');
    console.log('A pauses, B starts in the same box, A continues without being locked: passed');

    await b.page.locator('#note-agenda').click();
    const saveGate = Promise.withResolvers();
    const readGate = Promise.withResolvers();
    const heldFrom = a.typing.length;
    const agendaSignals = () => a.typing.slice(heldFrom).filter((m) => m.field === 'info:agenda');
    const events = [];
    const recordEvent = (event, details = {}) => { events.push({ at: performance.now(), event, ...details }); };
    const firstUnlock = () => events.find((e) => e.event === 'B DOM' && !e.locked);
    await b.page.exposeFunction('reportAgendaEvent', recordEvent);
    await b.page.evaluate(() => {
      const agenda = () => document.querySelector('#note-agenda');
      let locked = agenda().readOnly;
      let read = 'idle';
      const record = (event, details) => window.reportAgendaEvent(event, { browserAt: Date.now(), ...details });
      const observer = new MutationObserver(() => {
        const el = agenda();
        if (!el || el.readOnly === locked) return;
        locked = el.readOnly;
        const state = { locked, value: el.value, read };
        record('B DOM', state);
      });
      observer.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['readonly'] });
      const fetch = window.fetch;
      window.fetch = (...args) => {
        const url = new URL(args[0].url ?? args[0], location.href);
        if (!url.pathname.endsWith('/inputs') || url.searchParams.get('part') !== 'info') return fetch(...args);
        read = 'pending';
        record('B fetch started');
        return fetch(...args).then((response) => {
          read = 'answered';
          record('B fetch answered', { status: response.status });
          return response;
        });
      };
      window.agendaProbe = {
        record,
        async checkpoint(phase) {
          const el = agenda();
          const state = { locked: el.readOnly, value: el.value, read };
          await record(phase, state);
          return state;
        },
        stop() { observer.disconnect(); window.fetch = fetch; },
      };
    });
    try {
      hold = { name: 'A', unit: 'agenda', arrived: () => recordEvent('save held'), release: saveGate.promise };
      a.observeTyping = (m) => { if (m.field === 'info:agenda') recordEvent('A sent', { on: m.on }); };
      await a.page.locator('#note-agenda').click();
      await a.page.keyboard.press('End');
      const offWaitEnds = performance.now() + OFF_WAIT_CAP_MS;
      recordEvent('A input begins', { offWaitEnds });
      await a.page.keyboard.type(' held', { delay: 80 });
      const expected = await a.page.locator('#note-agenda').inputValue();
      assert.ok(expected.endsWith(' held'));
      await waitUntil(() => events.some((e) => e.event === 'save held'), OFF_WAIT_CAP_MS, 'timeout waiting for A save');
      const refreshDeadline = performance.now() + 1800;
      await waitUntil(() => agendaSignals().filter((m) => m.on).length >= 4, 1800, 'timeout waiting for A on refreshes');
      await waitUntil(() => firstUnlock() || events.filter((e) => e.event === 'B received' && e.on).length >= 4,
        refreshDeadline - performance.now(), 'timeout waiting for A refreshes to reach B');
      const heldAt = events.find((e) => e.event === 'save held').at;
      await new Promise((resolve) => setTimeout(resolve, Math.max(0, heldAt + 1800 - performance.now())));
      const saving = await b.page.evaluate(() => window.agendaProbe.checkpoint('save blocked'));
      assert.equal(saving.locked, true, "B stays locked while A's save is unanswered");
      assert.equal(firstUnlock(), undefined, 'no earlier unlock during the save');
      assert.deepEqual(agendaSignals().filter((m) => !m.on && m.at < offWaitEnds), [], 'no early off during the save');
      b.beforeInfoReply = async () => {
        recordEvent('B read held');
        await Promise.all([readGate.promise, new Promise((resolve) => setTimeout(resolve, 600))]);
        recordEvent('B read reply', { value: session.agenda });
      };
      recordEvent('save released');
      saveGate.resolve();
      const deadline = performance.now() + 3000;
      await waitUntil(() => events.some((e) => e.event === 'B read held'), deadline - performance.now(), 'timeout waiting for B read');
      await waitUntil(() => events.some((e) => e.event === 'B received' && !e.on),
        deadline - performance.now(), 'timeout waiting for B to receive A off');
      const reading = await b.page.evaluate(() => window.agendaProbe.checkpoint('read blocked'));
      assert.equal(reading.read, 'pending');
      assert.equal(reading.locked, true, 'B stays locked while its read is unanswered');
      assert.equal(firstUnlock(), undefined, 'no earlier unlock during the read');
      readGate.resolve();
      await waitUntil(firstUnlock, deadline - performance.now(), 'timeout waiting for B first unlock');
      const unlocked = firstUnlock();
      assert.equal(unlocked.read, 'answered', 'B first unlocked before its read response');
      assert.equal(unlocked.value, expected, "B unlocks only with A's last text already on screen");
      assert.equal(agendaSignals().at(-1).on, false);
    } finally {
      console.log('held agenda events', JSON.stringify(events));
      hold = null;
      delete a.observeTyping;
      delete b.beforeInfoReply;
      saveGate.resolve();
      readGate.resolve();
      await b.page.evaluate(() => { window.agendaProbe.stop(); delete window.agendaProbe; });
    }
    console.log("the off waits for the typist's save, and the waiter unlocks only after reading it: passed");

    await b.page.locator('#note-title').click();
    await b.page.keyboard.press('End');
    await compose(b.page, 'start', 'ㅎ');
    await typingTag(a.page, 'info:title').filter({ hasText: 'Example B 입력 중' }).waitFor({ timeout: 1000 });
    assert.equal(await readOnly(a.page, '#note-title'), true, 'Korean composition counts as typing');
    await compose(b.page, 'end', '한');
    await b.page.waitForFunction(() => document.querySelector('#note-title').value.endsWith('한'));
    const composed = performance.now();
    await waitUntil(async () => !(await readOnly(a.page, '#note-title')), 3000, `the title lock releases once the composed text is saved and read: ${JSON.stringify(b.typing.slice(-3).map((m) => [m.at - composed, m.on]))}`);
    console.log(`Korean composition in the title shows the indicator and locks the box on the other screen, released after ${performance.now() - composed} ms: passed`);

    await b.page.waitForTimeout(1500);
    let arrived, release;
    const held = new Promise((r) => { arrived = r; });
    hold = { name: 'B', unit: 'agenda', arrived, release: new Promise((r) => { release = r; }) };
    await b.page.locator('#note-agenda').click();
    await b.page.keyboard.press('End');
    await b.page.keyboard.type(' later');
    await held;
    serverScreen = 4;
    sendTo(screens.B, { t: 'hello', me: { id: 'B@example.com', ...identity('B') }, sessions: [], presence: presence(), screen: serverScreen });
    await b.page.getByRole('status').and(b.page.getByTestId('global-notice')).filter({ hasText: '새 버전이 있어 곧 새로 고칩니다.' }).waitFor();
    await b.page.waitForTimeout(6000);
    assert.equal(b.loads, 1, 'no reload while an info save is unanswered');
    await b.page.getByRole('button', { name: '세부 설정', exact: true }).click();
    await b.page.getByRole('dialog').waitFor();
    release();
    await b.page.waitForFunction(() => document.body.innerText.includes('저장됨'));
    assert.equal(session.agenda.endsWith(' later'), true);
    await b.page.waitForTimeout(4500);
    assert.equal(b.loads, 1, 'no reload while a dialog is open');
    await b.page.evaluate(() => outboxTx('readwrite', (jobs, chunks) => {
      jobs.put({ key: 'demo-left-rec', origin: 'recording', sid: 'demo-left-rec', step: 'chunks', produced: 1, elapsedSec: 5, stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: Date.now() });
      chunks.put({ sid: 'demo-left-rec', seq: 0, blob: new Blob(['x']) });
    }));
    await b.page.keyboard.press('Escape');
    await b.page.getByRole('dialog').waitFor({ state: 'detached' });
    await b.page.waitForTimeout(4500);
    assert.equal(b.loads, 1, 'no reload while recording chunks are left in the outbox');
    await b.page.evaluate(() => outboxTx('readwrite', (jobs, chunks) => { jobs.delete('demo-left-rec'); chunks.delete(['demo-left-rec', 0]); }));
    await waitUntil(async () => b.loads === 2, 8000, 'the stale screen reloads once nothing blocks it');
    await b.page.locator('#note-venue:enabled').waitFor();
    await b.page.getByRole('status').and(b.page.getByTestId('global-notice')).filter({ hasText: '새 버전이 있습니다. 새로 고쳐 주세요.' }).getByRole('button', { name: '새로 고침' }).waitFor();
    await b.page.waitForTimeout(5000);
    assert.equal(b.loads, 2, 'one automatic reload per server number per tab');
    console.log('a stale screen waits for unsaved info, an open dialog and outbox chunks, reloads once, then offers a button: passed');

    assert.deepEqual(a.errors, []);
    assert.deepEqual(b.errors, []);
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

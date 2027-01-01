// Run against a freshly built dist. All API/socket traffic is synthetic and intercepted.
const { memoRead, memoStore } = require('./memo-wire.cjs');
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { applyCas, readInfo } = require('./info-wire.cjs');

const legacy = (body) => {
  if (!body.info_cas) return body;
  const out = { session_id: body.session_id };
  for (const [unit, { value }] of Object.entries(body.info_cas)) {
    if (unit === 'participants') out.participants_text = value.text;
    else if (unit === 'project') Object.assign(out, value);
    else out[unit] = value;
  }
  return out;
};

async function cachedNavigation(browser) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, reducedMotion: 'no-preference' });
  let heldDetail = null, releaseDetail = () => {};
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [], workspaceReads = [];
    const a = 'synthetic-navigation-a', b = 'synthetic-navigation-b';
    const sessions = [a, b].map((sid) => ({ session_id: sid, title: `Example ${sid}`, status: 'completed', status_bucket: 'active' }));
    page.on('pageerror', (error) => errors.push(error.message));
    await context.addInitScript(() => {
      window.WebSocket = class {
        static OPEN = 1;
        static CONNECTING = 0;
        readyState = 1;
        constructor() { queueMicrotask(() => this.onopen?.()); }
        send() {}
      };
    });
    await context.route('**/*', async (route) => {
      const url = new URL(route.request().url()), pathname = url.pathname;
      if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
      if (pathname.startsWith('/meetings-app.')) return route.fulfill({ contentType: pathname.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(__dirname, '../dist', pathname.slice(1))) });
      const sid = url.searchParams.get('id') ?? url.searchParams.get('session_id');
      let data = { ok: true };
      if (pathname.endsWith('/profile-options')) data = { ok: true, audiences: [], short_confirm_sec: 60 };
      if (pathname.endsWith('/projects')) data = { ok: true, projects: [] };
      if (pathname.endsWith('/sessions')) data = { ok: true, sessions, total: sessions.length };
      if (pathname.endsWith('/session')) {
        if (sid === b) await heldDetail;
        data = { ok: true, session: sessions.find((s) => s.session_id === sid) };
      }
      if (pathname.endsWith('/inputs')) data = { ok: true, memo_blocks: [{ id: 'b1', text: `Example memo ${sid}` }], ...memoRead([{ id: 'b1', text: `Example memo ${sid}` }]), ...readInfo({ session: sessions.find((s) => s.session_id === sid), participants: `Example guest ${sid}` }) };
      if (pathname.endsWith('/versions')) data = { ok: true, versions: [], current_version: null };
      if (pathname.endsWith('/chat')) { workspaceReads.push(sid); data = { ok: true, messages: [] }; }
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    });
    const row = (sid) => page.getByRole('button', { name: `Example ${sid}`, exact: false });
    const newNote = page.getByRole('button', { name: '새 회의', exact: true });
    async function selected(sid) {
      await page.locator(`[data-note-sid="${sid}"]`).waitFor();
      await page.waitForFunction((title) => document.querySelector('#note-title:enabled')?.value === title, `Example ${sid}`);
      assert.equal(await row(sid).getAttribute('aria-current'), 'true', 'the requested row and visible note agree');
      assert.equal(await page.locator('#note-participants').inputValue(), `Example guest ${sid}`, 'the bound note is the selected meeting');
      await page.waitForFunction((last) => last === window.__lastChatSid, sid).catch(() => {});
      assert.equal(workspaceReads.at(-1), sid, 'the workspace loads that same meeting');
    }
    await page.goto(`https://realminute.example/#past-${a}`);
    await selected(a);
    await newNote.click();
    await page.locator('[data-note-view="local"]').waitFor();
    const prefetch = page.waitForResponse((response) => response.url().includes('/session?') && new URL(response.url()).searchParams.get('id') === b);
    await row(b).hover();
    await (await prefetch).finished();
    // B must open from its cache even while every subsequent detail read waits.
    heldDetail = new Promise((done) => { releaseDetail = done; });
    await row(b).dispatchEvent('click');
    await selected(b);
    releaseDetail(); heldDetail = null;

    for (const winner of ['newer row', 'new meeting']) {
      await row(a).dispatchEvent('click');
      await selected(a);
      heldDetail = new Promise((done) => { releaseDetail = done; });
      await row(b).dispatchEvent('click');
      if (winner === 'newer row') {
        await row(a).dispatchEvent('click');
        await selected(a);
      } else {
        await newNote.dispatchEvent('click');
        await page.locator('[data-note-view="local"]').waitFor();
      }
      releaseDetail(); heldDetail = null;
      await page.evaluate(() => new Promise((done) => setTimeout(done, 300)));
      if (winner === 'newer row') assert.equal(await page.locator('[data-note-sid]').getAttribute('data-note-sid'), a, 'the older read cannot take the note back');
      else assert.equal(await page.locator('[data-note-sid]').count(), 0, 'the older read cannot bring its meeting back over the new note');
    }
    assert.deepEqual(errors, []);
    console.log('Prefetched different-meeting navigation opens from cache and keeps the newer row / new-meeting choice: passed');
  } finally {
    releaseDetail();
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    await cachedNavigation(browser);
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    const errors = [], posts = [];
    const sid = 'synthetic-restore';
    const memoValues = () => page.evaluate(() => [...document.querySelectorAll('[data-memo-scope="past"] textarea')].map((el) => el.value));
    const session = { session_id: sid, title: 'Example saved title', status: 'completed', status_bucket: 'active', venue: 'Example saved room' };
    let deleted = false;
    const record = { session, participants: 'Example saved participant' };
    let memoBlocks = [{ id: 'b1', text: 'Example saved memo' }];
    page.on('pageerror', (error) => errors.push(error.message));
    await context.addInitScript(() => {
      window.WebSocket = class {
        static OPEN = 1;
        static CONNECTING = 0;
        readyState = 1;
        constructor() {
          window.__trashSocket = this;
          queueMicrotask(() => { this.onopen?.(); this.emit({ t: 'hello', sessions: [], presence: { online: [], editing: {}, memo_editing: {}, people: [] } }); });
        }
        send() {}
        emit(message) { this.onmessage?.({ data: JSON.stringify(message) }); }
      };
    });
    await context.route('**/*', async (route) => {
      const request = route.request(), url = new URL(request.url()), pathname = url.pathname;
      if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
      if (pathname.startsWith('/meetings-app.')) return route.fulfill({ contentType: pathname.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(__dirname, '../dist', pathname.slice(1))) });
      let data = { ok: true };
      if (pathname.endsWith('/profile-options')) data = { ok: true, audiences: [], short_confirm_sec: 60 };
      if (pathname.endsWith('/projects')) data = { ok: true, projects: [] };
      if (pathname.endsWith('/sessions')) data = { ok: true, sessions: deleted ? [] : [session], total: deleted ? 0 : 1 };
      if (pathname.endsWith('/session')) {
        if (deleted) return route.fulfill({ status: 404, contentType: 'application/json', body: '{"ok":false}' });
        data = { ok: true, session };
      }
      if (pathname.endsWith('/inputs')) data = url.searchParams.get('part') === 'info' ? { ok: true, ...readInfo(record) } : { ok: true, memo_blocks: memoBlocks, ...memoRead(memoBlocks), ...readInfo(record) };
      if (pathname.endsWith('/restore')) deleted = false;
      if (pathname.endsWith('/memo')) {
        const body = request.postDataJSON();
        posts.push(legacy(body));
        if (body.info_cas) data = applyCas(record, body);
        if (body.memo_lines) {
          const lines = memoStore(memoBlocks);
          const out = lines.post(body);
          memoBlocks = lines.blocks();
          return route.fulfill({ status: out.status, contentType: 'application/json', body: JSON.stringify(out.data) });
        }
      }
      if (pathname.endsWith('/versions')) data = { ok: true, versions: [], current_version: null };
      if (pathname.endsWith('/chat')) data = { ok: true, messages: [] };
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    });
    await page.goto(`https://realminute.example/#past-${sid}`);
    await page.locator('#note-title:enabled').waitFor();
    await page.clock.install();
    await page.clock.pauseAt(new Date(Date.now() + 1000));
    await page.locator('#note-project').selectOption('__etc__');
    await page.locator('#note-project-etc').waitFor();
    // Dispatch real input events without blur: all fields remain unsaved when
    // the deletion notice arrives, including the unchanged memo's information.
    await page.evaluate(() => {
      for (const [id, value] of Object.entries({
        'note-title': 'Example retained title final',
        'note-project-etc': 'Example retained project',
        'note-participants': 'Example retained guest',
        'note-venue': 'Example retained venue final',
      })) {
        const el = document.getElementById(id);
        const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
        el.dispatchEvent(new Event('input', { bubbles: true }));
      }
    });
    assert.equal(posts.length, 0, 'all draft fields are unsaved before trash');
    deleted = true;
    await page.evaluate((id) => window.__trashSocket.emit({ t: 'session', session: { session_id: id, status: 'deleted', note_revision: '' } }), sid);
    const kept = page.getByRole('region', { name: '회의 정보', exact: true });
    for (const value of ['Example retained title final', 'Example retained project', 'Example retained guest', 'Example retained venue final']) {
      await kept.getByText(value, { exact: false }).waitFor();
    }
    assert.equal(await page.locator('#note-title').count(), 0, 'trashed title is text');
    const beforeRestore = posts.length;
    await page.getByRole('button', { name: '복원', exact: true }).first().click();
    await page.getByText('휴지통에 있는 동안 적은 회의 정보와 메모를', { exact: false }).waitFor();
    assert.equal(posts.length, beforeRestore, 'restore never saves the retained information automatically');
    await page.getByText('보관한 내용 보기', { exact: true }).click();
    await page.getByRole('region', { name: '회의 정보', exact: true }).getByText('Example retained title final').waitFor();
    const saved = page.waitForResponse((response) => response.url().endsWith('/memo') && response.request().method() === 'POST');
    await page.getByRole('button', { name: '다시 넣기', exact: true }).click();
    await saved;
    assert.equal(posts.at(-1).session_id, sid);
    assert.equal(posts.at(-1).title, 'Example retained title final');
    assert.equal(posts.at(-1).venue, 'Example retained venue final');
    assert.equal(posts.at(-1).participants_text, 'Example retained guest');
    assert.equal(posts.at(-1).project, 'Example retained project');
    assert.equal(posts.at(-1).project_source, 'etc');
    assert.equal(posts.at(-1).memo_blocks, undefined, 'information-only acceptance preserves the saved memo');
    assert.equal(await page.locator('#note-title').inputValue(), 'Example retained title final');
    assert.equal(await page.locator('#note-participants').inputValue(), 'Example retained guest');
    assert.equal(await page.locator('#note-project-etc').inputValue(), 'Example retained project');
    assert.deepEqual(errors, []);
    console.log('Trash retained fields, explicit restore choice, accepted payload and rendered values: passed');

    const cycleStart = posts.length;
    for (const cycle of ['First', 'Second']) {
      await page.locator('#note-title:enabled').waitFor();
      await page.evaluate((label) => {
        const values = {
          '#note-title': `${label} example title`,
          '#note-project-etc': `${label} example project`,
          '#note-participants': `${label} example guest`,
          '#note-venue': `${label} example venue`,
          '[data-memo-scope="past"] textarea[data-block="b1"]': `${label} example memo`,
        };
        for (const [selector, value] of Object.entries(values)) {
          const el = document.querySelector(selector);
          const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
          el.dispatchEvent(new Event('input', { bubbles: true }));
        }
      }, cycle);
      assert.equal(posts.length, cycleStart, 'the current draft is still waiting for its timers');
      deleted = true;
      await page.evaluate((id) => {
        const message = { t: 'session', session: { session_id: id, status: 'deleted', note_revision: '' } };
        window.__trashSocket.emit(message);
        window.__trashSocket.emit(message); // A duplicate notice must not create another draft.
      }, sid);
      for (const field of ['title', 'project', 'guest', 'venue']) {
        await page.getByRole('region', { name: '회의 정보', exact: true }).getByText(`${cycle} example ${field}`, { exact: false }).waitFor();
      }
      await page.getByRole('region', { name: '회의 메모', exact: true }).getByText(`${cycle} example memo`, { exact: true }).waitFor();
      await page.getByRole('button', { name: '복원', exact: true }).first().click();
      await page.getByText('휴지통에 있는 동안 적은 회의 정보와 메모를', { exact: false }).waitFor();
      assert.equal(posts.length, cycleStart, 'restoration never publishes either draft before a choice');
      assert.equal(await page.locator('#note-title').inputValue(), 'Example retained title final');
      // Leave the first choice outstanding, then type and trash the second draft.
    }
    await page.getByText('보관한 글이 2개 있습니다.', { exact: false }).waitFor();
    await page.getByText('보관한 내용 보기', { exact: true }).click();
    const preview = page.getByRole('region', { name: '회의 정보', exact: true });
    await preview.getByText('Second example title', { exact: true }).waitFor();
    const secondSaved = page.waitForResponse((response) => {
      if (!response.url().endsWith('/memo') || response.request().method() !== 'POST') return false;
      return (response.request().postDataJSON().memo_lines ?? []).some((op) => op.op === 'put' && op.value?.text === 'Second example memo');
    });
    await page.getByRole('button', { name: '다시 넣기', exact: true }).click();
    await page.clock.runFor(1600);
    await secondSaved;
    assert.deepEqual(posts.slice(cycleStart).map((body) => ({
      session_id: body.session_id, title: body.title, venue: body.venue, participants_text: body.participants_text,
      project: body.project, project_source: body.project_source, project_id: body.project_id,
      memo: (body.memo_lines ?? []).filter((op) => op.op === 'put').map((op) => op.value.text)[0], via: body.via,
    })), [
      { session_id: sid, title: 'Second example title', venue: 'Second example venue', participants_text: 'Second example guest', project: 'Second example project', project_source: 'etc', project_id: '', memo: undefined, via: undefined },
      { session_id: sid, title: undefined, venue: undefined, participants_text: undefined, project: undefined, project_source: undefined, project_id: undefined, memo: 'Second example memo', via: undefined },
    ]);
    await page.getByText('보관한 내용 보기', { exact: true }).evaluate((summary) => { summary.parentElement.open = true; });
    await preview.getByText('First example title', { exact: true }).waitFor();
    await page.getByRole('region', { name: '회의 메모', exact: true }).getByText('First example memo', { exact: true }).waitFor();
    assert.equal(await page.locator('#note-title').inputValue(), 'Second example title', 'the older offer is a preview, not an automatic merge');
    await page.getByRole('button', { name: '버리기', exact: true }).click();
    await page.clock.runFor(1600);
    assert.equal(posts.length, cycleStart + 2, 'dismissing the older draft writes nothing');
    assert.equal(await page.getByText('보관한 내용 보기', { exact: true }).count(), 0, 'duplicate notices created no extra choice');
    await page.reload();
    await page.locator('#note-title:enabled').waitFor();
    assert.equal(await page.locator('#note-title').inputValue(), 'Second example title');
    assert.equal(await page.locator('#note-participants').inputValue(), 'Second example guest');
    assert.equal(await page.locator('#note-project-etc').inputValue(), 'Second example project');
    assert.equal(await page.locator('#note-venue').inputValue(), 'Second example venue');
    assert.ok((await memoValues()).includes('Second example memo'), 'the accepted memo reaches the reopened note with a fresh line identity');
    assert.ok((await memoValues()).includes('Example saved memo'), 'the saved row still exists alongside the restored row');
    assert.deepEqual(errors, []);
    console.log('Repeated trash keeps the newest visible draft, preserves the earlier choice and persists only accepted content: passed');

    const withSettings = async (fn) => {
      await page.getByRole('button', { name: '세부 설정', exact: true }).click();
      await page.locator('#note-purpose').waitFor();
      const out = await fn();
      await page.keyboard.press('Escape');
      await page.getByRole('dialog').waitFor({ state: 'detached' });
      return out;
    };
    const readPurpose = () => withSettings(() => page.locator('#note-purpose').inputValue());
    const purposeStart = posts.length;
    const savedAgenda = await page.locator('#note-agenda').inputValue();
    const savedPurpose = await readPurpose();
    for (const [label, purpose, purposeLabel] of [
      ['First', 'research', '현황·수요 파악'],
      ['Second', 'progress', '업무·진행 점검'],
    ]) {
      const agenda = `${label} example agenda\nReview example next steps`;
      // No blur or advancing timers: only the new information fields are dirty.
      await page.evaluate(({ agenda }) => {
        const area = document.getElementById('note-agenda');
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(area, agenda);
        area.dispatchEvent(new Event('input', { bubbles: true }));
      }, { agenda });
      await withSettings(() => page.evaluate((purpose) => {
        const select = document.getElementById('note-purpose');
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(select, purpose);
        select.dispatchEvent(new Event('change', { bubbles: true }));
      }, purpose));
      assert.equal(posts.length, purposeStart);
      deleted = true;
      await page.evaluate((id) => {
        const message = { t: 'session', session: { session_id: id, status: 'deleted', note_revision: '' } };
        window.__trashSocket.emit(message);
        window.__trashSocket.emit(message);
      }, sid);
      const information = page.getByRole('region', { name: '회의 정보', exact: true });
      await information.getByText(`안건: ${agenda}`, { exact: true }).waitFor();
      await information.getByText(`회의 성격: ${purposeLabel}`, { exact: true }).waitFor();
      assert.equal(await page.locator('#note-agenda, #note-purpose').count(), 0, 'trashed agenda and purpose are copyable text');
      await page.clock.runFor(1600);
      await page.getByRole('button', { name: '복원', exact: true }).first().click();
      await page.locator('#note-agenda').waitFor();
      await page.clock.runFor(1600);
      await page.getByText('휴지통에 있는 동안 적은 회의 정보와 메모를', { exact: false }).waitFor();
      assert.equal(posts.length, purposeStart, 'neither information-only draft is automatically saved');
      assert.equal(await page.locator('#note-agenda').inputValue(), savedAgenda);
      assert.equal(await readPurpose(), savedPurpose);
    }
    await page.getByText('보관한 글이 2개 있습니다.', { exact: false }).waitFor();
    await page.getByText('보관한 내용 보기', { exact: true }).evaluate((summary) => { summary.parentElement.open = true; });
    const purposePreview = page.getByRole('region', { name: '회의 정보', exact: true });
    await purposePreview.getByText('안건: Second example agenda\nReview example next steps', { exact: true }).waitFor();
    await purposePreview.getByText('회의 성격: 업무·진행 점검', { exact: true }).waitFor();
    const purposeSaved = page.waitForResponse((response) => response.url().endsWith('/memo')
      && response.request().method() === 'POST' && response.request().postDataJSON().info_cas?.meeting_purpose?.value === 'progress');
    await page.getByRole('button', { name: '다시 넣기', exact: true }).click();
    await purposeSaved;
    await page.clock.runFor(1600);
    assert.deepEqual(posts.slice(purposeStart), [{
      session_id: sid, agenda: 'Second example agenda\nReview example next steps', meeting_purpose: 'progress',
    }], 'agenda/purpose-only acceptance never sends memo blocks or unrelated information');
    await page.getByText('보관한 내용 보기', { exact: true }).evaluate((summary) => { summary.parentElement.open = true; });
    await purposePreview.getByText('안건: First example agenda\nReview example next steps', { exact: true }).waitFor();
    await purposePreview.getByText('회의 성격: 현황·수요 파악', { exact: true }).waitFor();
    assert.equal(await page.locator('#note-agenda').inputValue(), 'Second example agenda\nReview example next steps');
    assert.equal(await readPurpose(), 'progress');
    await page.getByRole('button', { name: '버리기', exact: true }).click();
    await page.clock.runFor(1600);
    assert.equal(posts.length, purposeStart + 1, 'discarding the earlier agenda and purpose writes nothing');
    assert.equal(await page.getByText('보관한 내용 보기', { exact: true }).count(), 0);
    await page.reload();
    await page.locator('#note-agenda:enabled').waitFor();
    assert.equal(await page.locator('#note-agenda').inputValue(), 'Second example agenda\nReview example next steps');
    assert.equal(await readPurpose(), 'progress');
    assert.ok((await memoValues()).includes('Second example memo'), 'the accepted memo reaches the reopened note with a fresh line identity');
    assert.ok((await memoValues()).includes('Example saved memo'), 'the saved row still exists alongside the restored row');
    assert.deepEqual(errors, []);
    console.log('Agenda and purpose survive read-only trash, repeated choices, exact information-only acceptance and reload: passed');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

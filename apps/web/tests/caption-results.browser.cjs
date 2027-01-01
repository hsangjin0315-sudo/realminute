const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { chromium } = require('playwright');

const MARKER = '합성자막';

(async () => {
  const repo = path.resolve(__dirname, '../../..');
  const evidence = path.join(repo, '.audit', 'CAP-05A-evidence');
  fs.mkdirSync(evidence, { recursive: true });
  let child, browser;
  let stderr = '';
  try {
    child = spawn('python3', [path.join(repo, 'server/tests/caption_results_browser_host.py'), path.join(repo, 'apps/web/dist')], {
      cwd: repo, env: { ...process.env, PYTHONPATH: path.join(repo, 'server/src'), PYTHONDONTWRITEBYTECODE: '1', MINUTES_PRETRANSCRIBE: '0' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    child.stderr.on('data', (chunk) => { stderr += chunk; });
    const port = await new Promise((resolve, reject) => {
      let output = '';
      const timer = setTimeout(() => reject(new Error('owned HTTP host did not start: ' + stderr)), 15000);
      child.stdout.on('data', (chunk) => {
        output += chunk;
        if (output.includes('\n')) { clearTimeout(timer); resolve(JSON.parse(output.split('\n')[0]).port); }
      });
      child.once('exit', (code) => { clearTimeout(timer); reject(new Error('host exit ' + code + ': ' + stderr)); });
    });
    const base = 'http://127.0.0.1:' + port;
    const state = () => fetch(base + '/state').then((r) => r.json());
    const control = (value) => fetch(base + '/control', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) });
    const until = async (predicate, timeout = 20000) => {
      const deadline = Date.now() + timeout;
      let latest;
      do {
        latest = await state();
        if (predicate(latest)) return latest;
        await new Promise((resolve) => setTimeout(resolve, 150));
      } while (Date.now() < deadline);
      throw new Error('predicate timed out: ' + JSON.stringify(latest));
    };
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-audio-output'] });
    const context = await browser.newContext({ viewport: { width: 390, height: 568 }, hasTouch: true });
    await context.addInitScript(() => {
      window.__snapStats = { requests: 0, inflight: 0, maxInflight: 0, cursors: [], faults429: 0 };
      window.__fetchedUrls = [];
      window.__captionRenderFaultArmed = false;
      window.__captionRenderFaultCount = 0;
      const origMap = Array.prototype.map;
      Array.prototype.map = function (...args) {
        if (window.__captionRenderFaultArmed && this.length > 0 && this[0] && typeof this[0] === 'object' && 'revision' in this[0] && 'text' in this[0] && !('firstSeq' in this[0])) {
          window.__captionRenderFaultCount += 1;
          throw new Error('synthetic caption render fault');
        }
        return origMap.apply(this, args);
      };
      const nativeFetch = window.fetch.bind(window);
      const stats = () => window.__snapStats;
      window.fetch = async (url, init) => {
        const href = typeof url === 'string' ? url : url.url;
        window.__fetchedUrls.push(href);
        if (href.includes('/captions/snapshot')) {
          stats().requests += 1;
          stats().inflight += 1;
          stats().maxInflight = Math.max(stats().maxInflight, stats().inflight);
          try { stats().cursors.push(JSON.parse(init.body).cursor ?? null); } catch (ignored) {}
          let settled = false;
          const done = () => { if (!settled) { settled = true; stats().inflight -= 1; } };
          init?.signal?.addEventListener('abort', done, { once: true });
          let response;
          try {
            response = await nativeFetch(url, init);
          } catch (error) {
            done();
            throw error;
          }
          if (response.status === 429) stats().faults429 += 1;
          if (!response.body) { done(); return response; }
          const reader = response.body.getReader();
          const stream = new ReadableStream({
            async start(controller) {
              try {
                for (;;) {
                  const next = await reader.read();
                  if (next.done) break;
                  controller.enqueue(next.value);
                }
              } catch (error) {
                try { controller.error(error); } catch (ignored) {}
                return;
              } finally {
                done();
                try { reader.releaseLock(); } catch (ignored) {}
              }
              try { controller.close(); } catch (ignored) {}
            },
            async cancel(reason) {
              try { await reader.cancel(reason); } catch (ignored) {}
              done();
            },
          });
          return new Response(stream, { status: response.status, statusText: response.statusText, headers: response.headers });
        }
        return nativeFetch(url, init);
      };
    });
    const page = await context.newPage();
    await page.addInitScript(() => localStorage.setItem('rm-caption-stream-enabled-v1', '1'));
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    const panelState = () => page.evaluate(() => {
      const section = document.querySelector('[data-caption-panel]');
      if (!section) return { kind: 'absent', texts: [] };
      return {
        kind: section.getAttribute('data-caption-panel'),
        texts: [...section.querySelectorAll('p')].map((p) => p.innerText),
        notes: [...section.querySelectorAll('[data-pane-state]')].map((note) => note.innerText),
      };
    });
    const said = (panel) => [...panel.texts, ...(panel.notes ?? [])].join('\n');
    const waitPanel = (kind, timeout = 20000) => page.waitForFunction((wanted) => {
      const section = document.querySelector('[data-caption-panel]');
      return (section ? section.getAttribute('data-caption-panel') : 'absent') === wanted;
    }, kind, { timeout });
    const sidOfPage = () => page.evaluate(() => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid'));
    const realSession = async (sid) => (await (await fetch(base + '/api/meetings/session?id=' + encodeURIComponent(sid)).then((r) => r.json())).session);
    const framesOf = (data) => data.frames.length;

    const seeded = await fetch(base + '/api/meetings/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
      body: JSON.stringify({ prepare: true, title: '합성 회의 A' }),
    }).then((r) => r.json());
    const sidA = seeded.session_id;
    assert.ok(sidA, 'first prepared meeting is seeded on the server');

    const doc = await page.goto(base);
    assert.equal(doc.headers()['content-security-policy'], "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'; object-src 'none'");
    const provenance = await page.evaluate(() => window.__captionSynth && { installed: window.__captionSynth.installed, origin: window.__captionSynth.origin });
    assert.deepEqual(provenance, { installed: true, origin: 'caption-preview-host' });
    let synth = await page.evaluate(() => window.__captionSynth.describe());
    assert.equal(synth.failures, 0, 'no native microphone fallback is used');
    assert.equal(synth.streamsReturned, 0);
    await until((data) => data.sockets >= 1);

    await page.getByRole('button', { name: '새 회의' }).click();
    await page.waitForFunction(() => Boolean(document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid')), null, { timeout: 20000 });
    await page.locator('[data-record-start]').waitFor({ state: 'visible', timeout: 20000 });
    const sidB = await sidOfPage();
    assert.ok(sidB && sidB !== sidA, 'a second meeting is prepared');
    const openSid = async (wanted) => {
      if ((await sidOfPage()) === wanted) return;
      await page.getByRole('button', { name: '목록으로' }).first().click();
      await page.waitForFunction(() => document.querySelectorAll('aside[aria-label="회의 목록"] ul li button').length >= 2, null, { timeout: 20000 });
      const wantSeeded = wanted === sidA;
      await page.evaluate((pickSeeded) => {
        const rows = [...document.querySelectorAll('aside[aria-label="회의 목록"] ul li button')];
        const target = rows.find((b) => b.innerText.includes('합성 회의 A') === pickSeeded)
          || rows.find((b) => b.getAttribute('aria-current') !== 'true')
          || rows[0];
        target.click();
      }, wantSeeded);
      await page.waitForFunction((targetSid) => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') === targetSid, wanted, { timeout: 20000 });
    };
    const switchRow = async () => {
      const here = await sidOfPage();
      await openSid(here === sidA ? sidB : sidA);
    };
    const backToRecording = async (sid) => openSid(sid);
    const switchAway = switchRow;

    const dock = page.getByRole('region', { name: '녹음·올리기·진행 상태' });
    const dockStatus = dock.getByRole('status');
    const announcement = await dockStatus.first().elementHandle();
    const assertRecordingStatus = async (label) => {
      assert.deepEqual((await dockStatus.allTextContents()).filter((text) => text === label), [label]);
      assert.equal(await announcement.evaluate((region, expected) => region.isConnected && region.textContent === expected, label), true);
    };
    const saveStatus = dockStatus.filter({ hasText: /이 기기에 남은 녹음|보낼 음성 없음|저장됨|보내는 중|저장 안 됨/ });

    await page.evaluate(() => { window.__captionFailArmed = true; });
    await page.locator('[data-record-start]').click();
    await page.getByRole('button', { name: '일시정지' }).waitFor({ state: 'visible', timeout: 20000 });
    await assertRecordingStatus('녹음 중');
    await saveStatus.waitFor({ state: 'visible' });
    await page.getByRole('textbox', { name: '새 메모 블록' }).focus();
    await page.evaluate(() => {
      Object.defineProperty(window.visualViewport, 'height', { configurable: true, value: 350 });
      window.visualViewport.dispatchEvent(new Event('resize'));
    });
    await dock.getByRole('button', { name: '키보드 닫기' }).waitFor({ state: 'visible' });
    await assertRecordingStatus('녹음 중');
    await page.evaluate(() => {
      delete window.visualViewport.height;
      window.visualViewport.dispatchEvent(new Event('resize'));
    });
    await saveStatus.waitFor({ state: 'visible' });
    const failCount = await page.evaluate(() => window.__captionFailCount);
    assert.equal(failCount, 1, 'caption-only AudioContext failure is isolated');
    const opensBefore = (await state()).opens;
    assert.equal(opensBefore, 0, 'failed caption construction sends no open request');
    await waitPanel('failed');
    const failing = await panelState();
    assert.ok(said(failing).includes('녹음은 계속되고 있습니다'), 'failed panel keeps the original recording notice');
    const stuckChunks = (await state()).chunks;
    await page.waitForTimeout(2500);
    assert.ok((await state()).chunks > stuckChunks, 'original chunks continue while the caption fails');
    synth = await page.evaluate(() => window.__captionSynth.describe());
    assert.ok(synth.streamsReturned >= 1, 'synthetic microphone supplies a real track');
    assert.equal(synth.failures, 0, 'no native microphone fallback is used');
    assert.ok(synth.streams[0].tracks.some((t) => t.readyState === 'live'), 'synthetic stream carries live tracks');

    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).waitFor({ state: 'visible', timeout: 20000 });
    await assertRecordingStatus('일시정지 중');
    await saveStatus.waitFor({ state: 'visible' });
    await waitPanel('paused');
    const paused = await panelState();
    assert.ok(said(paused).includes('자막을 잠시 멈췄습니다.'), 'paused panel is shown');
    assert.ok(!said(paused).includes('녹음은 계속되고 있습니다'), 'paused panel never claims the original recording continues');
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await page.waitForFunction(() => {
      const section = document.querySelector('[data-caption-panel]');
      if (!section || section.getAttribute('data-caption-panel') !== 'live') return false;
      const lines = [...section.querySelectorAll('p')].map((p) => p.innerText);
      const finals = lines.filter((t) => t.includes('합성자막확정-'));
      const partials = lines.filter((t) => t.includes('합성자막진행-'));
      return finals.length === 3 && partials.length === 1 && lines.length === 4;
    }, null, { timeout: 20000 });
    const live = await panelState();
    assert.equal(live.kind, 'live');
    assert.ok(live.texts.length <= 4, 'at most three finals plus one partial: ' + JSON.stringify(live.texts));
    assert.equal(live.texts.filter((t) => t.includes('합성자막확정-')).length, 3, 'window caps at three finals');
    const first = (await until((data) => data.runs.some((r) => r.frames >= 4) && data.emits >= 4)).runs[0];
    assert.ok(first.frames >= 4 && first.peak > 1000, 'actual PCM reaches the fake provider');
    const sockets = (await until((data) => data.sockets >= 1)).sockets;
    assert.ok(sockets >= 1, 'the app holds a real live socket');

    const layout390 = await page.evaluate(() => {
      const panel = document.querySelector('[data-caption-panel="live"]');
      const dock = document.querySelector('[role="region"][aria-label="녹음·올리기·진행 상태"]');
      const pauseBtn = document.querySelector('button[aria-label="일시정지"]');
      if (!panel || !dock || !pauseBtn) return null;
      panel.scrollIntoView({ block: 'nearest' });
      const panelRect = panel.getBoundingClientRect();
      const dockRect = dock.getBoundingClientRect();
      const pauseRect = pauseBtn.getBoundingClientRect();
      const panelStyle = window.getComputedStyle(panel);
      const dockStyle = window.getComputedStyle(dock);
      const cx = pauseRect.left + pauseRect.width / 2;
      const cy = pauseRect.top + pauseRect.height / 2;
      const hit = document.elementFromPoint(cx, cy);
      return {
        dockMode: dock.getAttribute('data-mode'),
        panelBorderBottom: panelStyle.borderBottomWidth,
        dockPosition: dockStyle.position,
        panelBottom: panelRect.bottom,
        dockTop: dockRect.top,
        dockBottom: dockRect.bottom,
        pauseWidth: pauseRect.width,
        pauseHeight: pauseRect.height,
        pauseHit: Boolean(hit && (hit === pauseBtn || pauseBtn.contains(hit))),
      };
    });
    assert.ok(layout390, 'panel and active RecorderDock coexist at 390x568');
    assert.equal(layout390.dockMode, 'recording');
    assert.notEqual(layout390.panelBorderBottom, '0px', 'production CSS styles the caption panel');
    assert.equal(layout390.dockPosition, 'fixed', 'production CSS positions the mobile dock');
    assert.ok(layout390.panelBottom <= layout390.dockTop + 2, 'caption panel sits above the active RecorderDock');
    assert.ok(layout390.dockBottom <= 568.5 && layout390.pauseWidth >= 44 && layout390.pauseHeight >= 44 && layout390.pauseHit, 'active RecorderDock button is inside 390x568 and hit-testable');
    await page.screenshot({ path: path.join(evidence, 'caption-panel-390.png') });

    await control({ pause_delay: 1.5 });
    const opensAck = (await state()).opens;
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await page.waitForTimeout(700);
    assert.equal((await panelState()).kind, 'paused', 'a delayed resume ack never opens a run early');
    assert.equal((await state()).opens, opensAck, 'no caption run opens before the resume ack');
    await waitPanel('live', 20000);

    const sid = await sidOfPage();
    assert.ok(sid, 'recording meeting sid is on the page');
    const opensHiddenAck = (await state()).opens;
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await switchAway();
    await page.waitForFunction(() => !document.querySelector('[data-caption-panel]'), null, { timeout: 20000 });
    await page.waitForTimeout(3400);
    assert.equal((await state()).opens, opensHiddenAck, 'late resume ack in a hidden view never opens a caption run');
    await control({ pause_delay: 0 });
    await backToRecording(sid);
    await waitPanel('live');
    const session = await realSession(sid);
    await control({ spoof_session: { sid, owner: 'other@example.com', note_revision: session.note_revision } });
    await waitPanel('paused');
    await control({ spoof_session: { sid, owner: session.owner, note_revision: session.note_revision, status: session.status } });
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await waitPanel('live');
    await control({ spoof_session: { sid, owner: session.owner, note_revision: 'tampered-2' } });
    await waitPanel('paused');
    await control({ spoof_session: { sid, owner: session.owner, note_revision: session.note_revision, status: session.status } });
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await waitPanel('live');
    await control({ spoof_session: { sid, owner: session.owner, note_revision: session.note_revision, status: 'deleted' } });
    await page.waitForFunction(() => {
      const section = document.querySelector('[data-caption-panel]');
      return !section || section.getAttribute('data-caption-panel') !== 'live';
    }, null, { timeout: 20000 });
    await control({ spoof_session: { sid, owner: session.owner, note_revision: session.note_revision, status: 'recording' } });
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await waitPanel('live');

    await control({ snapshot_malformed_once: true });
    await waitPanel('failed');
    const malformed = await panelState();
    assert.ok(said(malformed).includes('자막 연결에 실패했습니다'), 'malformed response ends in the failed panel');
    const malformedChunks = (await state()).chunks;
    await page.waitForTimeout(2500);
    assert.ok((await state()).chunks > malformedChunks, 'original chunks continue through a malformed snapshot');
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await waitPanel('live');

    const statsBefore = await page.evaluate(() => ({ ...window.__snapStats }));
    await control({ snapshot_429: 2 });
    await page.waitForFunction(() => window.__snapStats.faults429 >= 2, null, { timeout: 20000 });
    await waitPanel('live', 20000);
    const statsAfter = await page.evaluate(() => ({ ...window.__snapStats }));
    assert.ok(statsAfter.requests >= statsBefore.requests + 3, 'transient faults are retried with backoff');
    assert.equal(statsAfter.maxInflight, 1, 'retries never overlap the poll, headers through body');

    await control({ snapshot_delay: 1.5 });
    await page.waitForTimeout(1300);
    await control({ snapshot_delay: 0 });
    await page.waitForFunction(() => {
      const section = document.querySelector('[data-caption-panel="live"]');
      return Boolean(section && (section.innerText || '').includes('합성자막확정-'));
    }, null, { timeout: 20000 });

    await page.evaluate(() => { window.__captionRenderFaultArmed = true; });
    await waitPanel('failed', 20000);
    await page.evaluate(() => { window.__captionRenderFaultArmed = false; });
    assert.ok((await page.evaluate(() => window.__captionRenderFaultCount)) >= 1, 'CaptionBoundary catches a render fault in the actual App');
    const renderFaultChunks = (await state()).chunks;
    await page.waitForTimeout(2000);
    assert.ok((await state()).chunks > renderFaultChunks, 'original chunks continue through a panel render fault');
    await switchAway();
    await backToRecording(sid);
    await waitPanel('live', 20000);

    await control({ fail_provider: true });
    await waitPanel('failed');
    const providerFailed = await panelState();
    assert.ok(said(providerFailed).includes('녹음은 계속되고 있습니다'), 'provider failure keeps the original recording notice');
    const failingChunks = (await state()).chunks;
    await page.waitForTimeout(2500);
    assert.ok((await state()).chunks > failingChunks, 'original chunks continue while the provider fails');
    await control({ fail_provider: false });
    await control({ fail_budget: true });
    await page.getByRole('button', { name: '일시정지' }).click();
    await page.getByRole('button', { name: '다시 녹음' }).click();
    await waitPanel('failed');
    const budgetFailed = await panelState();
    assert.ok(said(budgetFailed).includes('자막 사용 한도를 다 썼습니다. 녹음은 계속되고 있습니다.'), 'exhausted caption budget is named on the panel');
    assert.ok(!said(budgetFailed).includes('자막 연결에 실패했습니다'), 'budget exhaustion does not show the generic failure');
    await control({ fail_budget: false });

    await page.getByRole('button', { name: primaryFinish }).click();
    await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    const shortMake = page.getByRole('group', { name: '짧은 녹음 확인' }).getByRole('button', { name: '회의록 만들기' });
    await shortMake.waitFor({ state: 'visible', timeout: 20000 });
    await shortMake.click();
    await page.waitForTimeout(2000);
    const stopped1 = await fetch(base + '/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sid }) }).then((r) => r.json());
    assert.equal(stopped1.status, 'completed');
    assert.ok(stopped1.seconds > 8 && stopped1.chunks >= 8 && stopped1.peak > 1000, JSON.stringify(stopped1));
    assert.deepEqual(stopped1.leftovers, [], 'caption text never reaches stored session files');

    await page.getByRole('button', { name: '목록으로' }).first().click();
    await page.getByRole('button', { name: '새 회의' }).click();
    await page.waitForFunction((prev) => {
      const cur = document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid');
      return Boolean(cur && cur !== prev);
    }, sid, { timeout: 20000 });
    await page.locator('[data-record-start]').waitFor({ state: 'visible', timeout: 20000 });
    await page.locator('[data-record-start]').click();
    await page.getByRole('button', { name: '일시정지' }).waitFor({ state: 'visible', timeout: 20000 });
    const sid2 = await sidOfPage();
    assert.ok(sid2 && sid2 !== sid, 'a second recording starts');
    await waitPanel('live');
    await control({ snapshot_oversize_once: true });
    await waitPanel('failed');
    const oversizeChunks = (await state()).chunks;
    await page.waitForTimeout(8500);
    assert.ok((await state()).chunks > oversizeChunks, 'original chunks continue past the body limit');
    await page.getByRole('button', { name: primaryFinish }).click();
    await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    await shortMake.waitFor({ state: 'visible', timeout: 20000 });
    await shortMake.click();
    await page.waitForTimeout(2000);
    const stopped2 = await fetch(base + '/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sid: sid2 }) }).then((r) => r.json());
    assert.equal(stopped2.status, 'completed');
    assert.ok(stopped2.seconds > 8 && stopped2.chunks >= 8 && stopped2.peak > 1000, JSON.stringify(stopped2));
    assert.deepEqual(stopped2.leftovers, [], 'caption text never reaches stored session files');
    assert.deepEqual(stopped2.transcripts, [], 'no transcript or minutes artifact is produced');
    assert.equal((await panelState()).kind, 'absent', 'caption panel and RAM view are cleared after stop');

    const storage = await page.evaluate(async () => {
      const values = [];
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        values.push(key + '=' + (key ? localStorage.getItem(key) : ''));
      }
      const dbs = await indexedDB.databases();
      const stores = [];
      for (const info of dbs) {
        const db = await new Promise((resolve, reject) => {
          const request = indexedDB.open(info.name);
          request.onsuccess = () => resolve(request.result);
          request.onerror = () => reject(request.error);
        });
        for (const name of db.objectStoreNames) {
          const records = await new Promise((resolve, reject) => {
            const tx = db.transaction(name, 'readonly');
            const query = tx.objectStore(name).getAll();
            query.onsuccess = () => resolve(query.result);
            query.onerror = () => reject(query.error);
          });
          for (const record of records) {
            for (const value of Object.values(record)) {
              if (value instanceof Blob) stores.push(await value.text());
              else if (typeof value === 'string') stores.push(value);
            }
          }
        }
        db.close();
      }
      return { keys: values, dbs: dbs.map((d) => d.name), stores };
    });
    assert.ok(!storage.keys.join('\n').includes(MARKER), 'caption text never reaches local storage');
    assert.ok(!storage.stores.join('\n').includes(MARKER), 'caption text never reaches indexed storage');
    const urls = await page.evaluate(() => window.__fetchedUrls);
    assert.ok(urls.some((href) => href.includes('/api/meetings/transcribe')), 'the stop flow attempts the minutes request');
    const blocked = await page.evaluate(() => document.body.innerText.includes('작업을 시작하지 못했습니다'));
    assert.ok(blocked, 'the test host block on transcription surfaces instead of an external call');
    synth = await page.evaluate(() => window.__captionSynth.describe());
    assert.equal(synth.failures, 0, 'no native microphone fallback is used');
    assert.ok(synth.streamsReturned >= 2, 'both recordings use the synthetic microphone');
    assert.deepEqual(errors, []);
    const stats = await page.evaluate(() => ({ ...window.__snapStats }));
    assert.ok(stats.requests >= 6, 'snapshot polls the same run');
    assert.equal(stats.maxInflight, 1, 'a single poll is ever in flight, headers through body');
    const dockButton = page.getByRole('button', { name: '녹음 시작', exact: true });
    assert.ok(!(await dockButton.count()), 'the dock leaves start mode once recording ends');
    const finalState = await state();
    assert.ok(finalState.worklets >= 1, 'static worklet module served over HTTP 200');
    console.log('PASS: actual App start, caption-only failure isolation, pause/resume, delayed ack, view switch, owner/revision/deletion retire, malformed, retry, late body, provider and body-limit faults, original decode, 390x568 coexistence');
    console.log(JSON.stringify({ stopped1, stopped2, opened: finalState.opens, worklets: finalState.worklets, ownedHostPid: child.pid }));
  } finally {
    if (browser) await browser.close();
    if (child && child.exitCode === null && child.signalCode === null) {
      const exited = new Promise((resolve) => child.once('exit', resolve));
      child.kill('SIGTERM');
      await Promise.race([exited, new Promise((resolve) => setTimeout(resolve, 4000))]);
      if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await exited; process.exitCode = 1; }
    }
    if (child && child.exitCode !== 0) process.exitCode = 1;
    if (child) console.log('CLEANUP: owned HTTP host exited', child.exitCode, child.signalCode);
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

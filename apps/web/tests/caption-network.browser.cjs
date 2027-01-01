const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const path = require('node:path');
const { chromium } = require('playwright');

const headers = { 'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/json' };
const caption = '[data-caption-panel]';
const final = '합성자막확정-';
const reconnecting = '자막에 다시 연결하고 있습니다.';
const gap = '일부 음성 구간의 자막이 누락됐습니다.';

async function main() {
  const repo = path.resolve(__dirname, '../../..');
  const host = spawn('python3', ['server/tests/caption_results_browser_host.py', 'apps/web/dist'], {
    cwd: repo, env: { ...process.env, PYTHONPATH: path.join(repo, 'server/src'), PYTHONDONTWRITEBYTECODE: '1', MINUTES_PRETRANSCRIBE: '0' },
    stdio: ['ignore', 'pipe', 'inherit'],
  });
  const exited = once(host, 'exit');
  let browser;
  try {
    let line = '';
    for await (const part of host.stdout) {
      line += part;
      if (line.includes('\n')) break;
    }
    const { port } = JSON.parse(line);
    const base = 'http://127.0.0.1:' + port;
    const state = () => fetch(base + '/state').then((r) => r.json());
    const post = (route, body) => fetch(base + route, { method: 'POST', headers, body: JSON.stringify(body) });
    const options = { viewport: { width: 390, height: 568 } };
    browser = await chromium.launch({ headless: true, executablePath: process.env.REALMINUTE_TEST_CHROME, args: ['--no-sandbox', '--disable-audio-output'] });
    const recorder = await browser.newPage(options);
    await recorder.addInitScript(() => localStorage.setItem('rm-caption-stream-enabled-v1', '1'));
    const recorderCdp = await recorder.context().newCDPSession(recorder);
    await setEmulatedOffline(recorder, recorderCdp, false);
    const errors = [];
    recorder.on('pageerror', (error) => errors.push(error.message));
    const captions = recorder.locator(caption);
    const pause = recorder.getByRole('button', { name: '일시정지', exact: true });
    const statuses = [];
    let frameRun = null;
    const httpFramesByRun = {};
    const wsFramesByRun = {};
    let wsRun = null;
    let lastObs = null;
    let dropPcm = false;
    let droppedPcm = 0;
    const noteHttpFrame = (run) => {
      if (typeof run !== 'string' || !run) return;
      frameRun = run;
      httpFramesByRun[run] = (httpFramesByRun[run] || 0) + 1;
      lastObs = { kind: 'http', run };
    };
    recorder.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname.endsWith('/caption-input/frame')) noteHttpFrame(url.searchParams.get('run'));
    });
    recorder.on('response', (response) => {
      const pathname = new URL(response.url()).pathname;
      if (pathname.includes('/caption') && (!response.ok() || pathname.endsWith('/open'))) statuses.push([pathname, response.status()]);
    });
    await recorder.routeWebSocket('**/api/meetings/ws', (route) => {
      const server = route.connectToServer();
      let bindRun = null;
      route.onMessage((message) => {
        if (typeof message === 'string') {
          let parsed = null;
          try { parsed = JSON.parse(message); } catch { parsed = null; }
          if (parsed && parsed.t === 'caption.bind' && typeof parsed.run === 'string') {
            bindRun = parsed.run;
            wsRun = bindRun;
            lastObs = { kind: 'ws', run: bindRun };
          }
          server.send(message);
          return;
        }
        if (bindRun !== null) {
          if (dropPcm) { droppedPcm += 1; return; }
          wsFramesByRun[bindRun] = (wsFramesByRun[bindRun] || 0) + 1;
        }
        server.send(message);
      });
      server.onMessage((message) => route.send(message));
    });
    const observedRun = () => (lastObs ? lastObs.run : null);
    const runFrameCount = (run) => (httpFramesByRun[run] || 0) + (wsFramesByRun[run] || 0);
    const assertRunFrames = (run) => assert.ok(run && runFrameCount(run) > 0, 'expected frames for run ' + run);
    const wsPcmTotal = () => Object.values(wsFramesByRun).reduce((sum, count) => sum + count, 0);
    const waitForText = (page, kind, text) => page.locator(`[data-caption-panel="${kind}"]`).getByText(text, { exact: false }).first().waitFor({ timeout: 14000 });
    const sameMeeting = async (page, sid) => assert.equal(await page.locator('[data-note-sid]').getAttribute('data-note-sid'), sid);
    const until = async (predicate) => {
      const deadline = performance.now() + 10000;
      for (;;) {
        const current = await state();
        if (predicate(current)) return current;
        if (performance.now() >= deadline) throw new Error('Unmet server condition: ' + JSON.stringify(current));
        await new Promise((resolve) => setTimeout(resolve, 125));
      }
    };
    const recover = async (page = recorder) => {
      try {
        await waitForText(page, 'live', final);
      } catch (error) {
        throw new Error(JSON.stringify({
          page: page === recorder ? 'recorder' : 'viewer',
          panel: await page.locator(caption).allInnerTexts(),
          status: statuses.slice(-12),
          state: await state(),
        }), { cause: error });
      }
    };
    const retained = async (page) => {
      await waitForText(page, 'retrying', reconnecting);
      await waitForText(page, 'retrying', final);
      const text = await page.locator(caption).innerText();
      assert.ok(!text.includes('합성자막진행-'), 'an unfinished line is cleared during reconnection');
      return text;
    };
    const waitForNewFinal = async (page, before) => {
      const ids = [...before.matchAll(/합성자막확정-(\d+)/g)].map((match) => Number(match[1]));
      const last = Math.max(...ids);
      assert.ok(Number.isFinite(last));
      await page.waitForFunction((previous) => {
        const current = document.querySelector('[data-caption-panel="live"]');
        return current && [...current.innerText.matchAll(/합성자막확정-(\d+)/g)].some((match) => Number(match[1]) > previous);
      }, last);
    };
    const trace = (scenario, evidence) => console.log(JSON.stringify({ scenario, ...evidence }));
    async function setEmulatedOffline(page, browserSession, offline) {
      await page.context().setOffline(offline);
      await browserSession.send('Network.overrideNetworkState', {
        offline,
        latency: 0,
        downloadThroughput: 1000000,
        uploadThroughput: 1000000,
        connectionType: offline ? 'none' : 'wifi',
      });
    }
    const openUrl = '**/api/meetings/caption-input/open';
    let lostOpen = false;
    await recorder.route(openUrl, async (route) => {
      if (lostOpen) return route.continue();
      lostOpen = (await route.fetch()).ok();
      await route.abort('connectionreset');
    });
    await recorder.goto(base);
    await recorder.getByRole('button', { name: '새 회의' }).click();
    const start = recorder.locator('[data-record-start]');
    await start.waitFor();
    const sid = await recorder.locator('[data-note-sid]').getAttribute('data-note-sid');
    await start.click();
    const startedAt = performance.now();
    await waitForText(recorder, 'retrying', reconnecting);
    await pause.waitFor();
    await recover();
    const initial = await state();
    const initialRun = observedRun();
    assert.ok(initialRun);
    assertRunFrames(initialRun);
    assert.ok(lostOpen && initial.opens >= 2 && initial.runs.length === 1);
    await recorder.unroute(openUrl);
    trace('first-open-response-lost', { opens: initial.opens, activeRuns: initial.runs.length, panel: await captions.innerText(),
      transport: lastObs ? lastObs.kind : 'none', wsPcmFrames: wsPcmTotal() });

    const viewer = await browser.newPage({ ...options, extraHTTPHeaders: { 'X-Synthetic-Identity': 'caption-viewer@example.com' } });
    const viewerCdp = await viewer.context().newCDPSession(viewer);
    await setEmulatedOffline(viewer, viewerCdp, false);
    viewer.on('pageerror', (error) => errors.push(error.message));
    await viewer.goto(base + '/?viewer=1#past-' + sid);
    await recover(viewer);

    await setEmulatedOffline(recorder, recorderCdp, true);
    assert.equal(await recorder.evaluate(() => navigator.onLine), false);
    const short = await retained(recorder);
    await setEmulatedOffline(recorder, recorderCdp, false);
    await waitForNewFinal(recorder, short);
    const afterShort = await state();
    assert.equal(afterShort.opens, initial.opens);
    assert.equal(observedRun(), initialRun);
    assertRunFrames(initialRun);
    trace('short-offline', { during: short, sameRun: true, after: await captions.innerText() });

    const beforeLong = await state();
    const offlineAt = performance.now();
    await setEmulatedOffline(recorder, recorderCdp, true);
    const during = await retained(recorder);
    const offlineChunks = (await state()).chunks;
    await recorder.waitForTimeout(Math.max(0, 9500 - (performance.now() - offlineAt)));
    assert.equal((await state()).runs.length, 0, 'the outage outlasts the server lease');
    await viewer.locator(caption).waitFor({ state: 'detached' });
    assert.equal(await captions.getAttribute('data-caption-panel'), 'retrying');
    assert.equal(await pause.isVisible(), true);
    assert.equal((await state()).chunks, offlineChunks, 'original chunks cannot reach the server during device offline');
    const stale = await post('/api/meetings/caption-input/open', { session_id: sid, sample_rate: 48000, note_revision: 'synthetic-stale-revision' });
    assert.equal(stale.status, 409);
    assert.equal((await stale.json()).block, 'caption-stale-run');
    assert.equal((await state()).runs.length, 0, 'the receiver refuses an outdated note even after the old lease disappears');
    await setEmulatedOffline(recorder, recorderCdp, false);
    await recover();
    await waitForText(recorder, 'live', gap);
    await recover(viewer);
    await sameMeeting(recorder, sid);
    await sameMeeting(viewer, sid);
    const afterLong = await until((current) => current.chunks > beforeLong.chunks + 3);
    const recoveredRun = observedRun();
    assert.notEqual(recoveredRun, initialRun);
    assertRunFrames(recoveredRun);
    assert.equal(afterLong.worklets, beforeLong.worklets, 'the same audio worklet feeds the new connection');
    trace('expired-run-offline', { during, after: await captions.innerText(), newRun: true, originalChunksBefore: beforeLong.chunks, originalChunksAfter: afterLong.chunks });

    const snapshot = '**/api/meetings/captions/snapshot';
    let rejectedSnapshots = 0;
    await recorder.route(snapshot, (route) => {
      rejectedSnapshots += 1;
      return route.abort('connectionreset');
    });
    const resultOnly = await retained(recorder);
    await recorder.waitForTimeout(8500);
    assert.ok(rejectedSnapshots >= 4, 'result polling survives the old retry limit');
    assert.equal(await captions.getAttribute('data-caption-panel'), 'retrying');
    assert.equal(observedRun(), recoveredRun, 'the receiver is still getting audio');
    assertRunFrames(recoveredRun);
    assert.equal(await recorder.evaluate(() => navigator.onLine), true);
    await recorder.unroute(snapshot);
    await waitForNewFinal(recorder, resultOnly);
    assert.equal((await state()).opens, afterLong.opens);
    trace('results-only-network-loss', { during: resultOnly, failedRequests: rejectedSnapshots, sameRun: true });

    const frame = '**/api/meetings/caption-input/frame?*';
    const wsAudioOnly = (wsFramesByRun[recoveredRun] || 0) > 0;
    if (wsAudioOnly) dropPcm = true;
    else await recorder.route(frame, (route) => route.abort('connectionreset'));
    const inputOnly = await retained(recorder);
    await until((current) => current.runs.length === 0);
    if (wsAudioOnly) dropPcm = false;
    else await recorder.unroute(frame);
    assert.equal(await recorder.evaluate(() => navigator.onLine), true);
    assert.equal(await captions.getAttribute('data-caption-panel'), 'retrying');
    await recover();
    await recover(viewer);
    assert.notEqual(observedRun(), recoveredRun);
    assertRunFrames(observedRun());
    trace('audio-input-only-network-loss', { during: inputOnly, newRun: true, droppedPcm,
      transport: wsAudioOnly ? 'ws-pcm-drop' : 'http' });

    const viewerBefore = await state();
    await setEmulatedOffline(viewer, viewerCdp, true);
    const watched = await retained(viewer);
    await setEmulatedOffline(viewer, viewerCdp, false);
    await waitForNewFinal(viewer, watched);
    assert.equal((await state()).opens, viewerBefore.opens);
    assert.equal((await viewer.evaluate(() => window.__captionSynth.describe())).streamsReturned, 0);
    trace('viewer-only-offline', { during: watched, sameRun: true });

    await setEmulatedOffline(recorder, recorderCdp, true);
    await retained(recorder);
    const pausedAt = performance.now();
    await pause.click();
    await waitForText(recorder, 'paused', '자막을 잠시 멈췄습니다.');
    await waitForText(recorder, 'paused', final);
    assert.ok(!(await captions.innerText()).includes(reconnecting), 'the pause message replaces reconnection status');
    await setEmulatedOffline(recorder, recorderCdp, false);
    await viewer.locator(caption).waitFor({ state: 'detached' });
    const paused = await state();
    assert.equal(paused.opens, viewerBefore.opens, 'reconnecting the browser does not bring back a paused caption');
    assert.ok(await recorder.getByRole('button', { name: '다시 녹음' }).isVisible());
    await recorder.getByRole('button', { name: '다시 녹음' }).click();
    const resumedAt = performance.now();
    await recover();
    await recover(viewer);
    trace('pause-while-offline', { openAttemptsWhilePaused: paused.opens - viewerBefore.opens, resumedByUser: true });

    const stopAt = performance.now();
    await recorder.getByRole('button', { name: primaryFinish, exact: true }).click();
    const shortNotice = recorder.getByRole('group', { name: '짧은 녹음 확인' });
    const stopped = recorder.waitForResponse((response) => response.url().endsWith('/api/meetings/stop') && response.ok());
    await recorder.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    await Promise.race([stopped, shortNotice.getByRole('button', { name: '회의록 만들기' }).click()]);
    await stopped;
    await Promise.all([recorder.locator(caption).waitFor({ state: 'detached' }), viewer.locator(caption).waitFor({ state: 'detached' })]);
    await until((current) => current.runs.length === 0);
    const archive = await post('/verify', { sid }).then((r) => r.json());
    assert.equal(archive.status, 'completed');
    const activeSeconds = (pausedAt - startedAt + stopAt - resumedAt) / 1000;
    assert.ok(archive.seconds >= activeSeconds - 5 && archive.peak > 1000, JSON.stringify({ archive, activeSeconds }));
    assert.deepEqual(archive.leftovers, [], 'live captions are not written into the meeting archive');
    assert.deepEqual(errors, []);
    trace('finish', { chrome: browser.version(), port, archive, activeSeconds });
  } finally {
    if (browser) await browser.close();
    if (host.exitCode === null && host.signalCode === null) host.kill('SIGTERM');
    const terminate = setTimeout(() => host.kill('SIGKILL'), 5000);
    const [code, signal] = await exited;
    clearTimeout(terminate);
    console.log('Owned caption test host exited', host.pid, code, signal);
    assert.equal(code, 0);
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });

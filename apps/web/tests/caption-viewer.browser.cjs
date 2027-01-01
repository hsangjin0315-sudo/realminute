const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const path = require('node:path');
const { chromium } = require('playwright');

const viewerIdentity = { 'X-Synthetic-Identity': 'caption-viewer@example.com' };
const revokedIdentity = { 'X-Synthetic-Identity': 'disallowed@example.com' };
const xhr = { 'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/json' };
const caption = '[data-caption-panel="live"]';
const marker = '합성자막';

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
    const post = (route, body, headers = xhr) =>
      fetch(base + route, { method: 'POST', headers, body: JSON.stringify(body) });
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-audio-output'] });
    const recorder = await browser.newPage({ viewport: { width: 390, height: 568 } });
    await recorder.addInitScript(() => localStorage.setItem('rm-caption-stream-enabled-v1', '1'));
    const errors = [];
    recorder.on('pageerror', (error) => errors.push(error.message));

    await recorder.goto(base);
    await recorder.getByRole('button', { name: '새 회의' }).click();
    const start = recorder.locator('[data-record-start]');
    await start.waitFor();
    const sid = await recorder.locator('[data-note-sid]').getAttribute('data-note-sid');
    assert.ok(sid);
    const opened = recorder.waitForResponse((response) => response.url().endsWith('/caption-input/open') && response.ok());
    await start.click();
    const run = await (await opened).json();
    try {
      await recorder.locator(caption).getByText(marker, { exact: false }).first().waitFor({ timeout: 12000 });
    } catch (error) {
      const { chunks, frames, emits } = await fetch(base + '/state').then((r) => r.json());
      const panel = await recorder.locator('[data-caption-panel]').allInnerTexts();
      throw new Error(JSON.stringify({ chunks, frames: frames.length, emits, panel, errors }), { cause: error });
    }

    const viewer = await browser.newPage({ viewport: { width: 390, height: 568 }, extraHTTPHeaders: viewerIdentity });
    viewer.on('pageerror', (error) => errors.push(error.message));
    const query = '/api/meetings/session?' + new URLSearchParams({ id: sid, part: 'captions' });
    const other = await post('/api/meetings/start', { prepare: true, title: '합성 구분 회의' }).then((r) => r.json());
    assert.ok(other.session_id && other.session_id !== sid);
    const viewerRequests = [];
    viewer.on('request', (request) => viewerRequests.push(request.url()));
    const captionRequestCount = () => viewerRequests.filter((url) => {
      const { pathname, searchParams } = new URL(url);
      return pathname === '/api/meetings/session' && searchParams.get('part') === 'captions' && searchParams.get('id') === sid;
    }).length;
    const go = (id) => viewer.goto(base + '/?viewer=1#past-' + id);
    const captionsOnViewer = () => viewer.locator(caption).getByText(marker, { exact: false }).first().waitFor();
    await go(sid);
    await captionsOnViewer();
    const snapshot = await fetch(base + query, { headers: viewerIdentity });
    assert.equal(snapshot.status, 200);
    assert.equal(snapshot.headers.get('cache-control'), 'no-store');
    const payload = await snapshot.json();
    assert.deepEqual(Object.keys(payload).sort(), ['captions', 'ok']);
    assert.deepEqual(Object.keys(payload.captions).sort(), ['finals', 'input_gaps', 'partial']);
    const captionLine = payload.captions.finals[0] ?? payload.captions.partial;
    assert.deepEqual(Object.keys(captionLine).sort(), ['id', 'revision', 'text']);
    assert.ok(!JSON.stringify(payload).includes(run.run));
    const denied = await fetch(base + query, { headers: revokedIdentity });
    assert.equal(denied.status, 401);
    assert.deepEqual(await denied.json(), { ok: false });
    const badOpen = await post('/api/meetings/caption-input/open', { session_id: sid, sample_rate: run.sample_rate }, { ...xhr, ...viewerIdentity });
    assert.equal(badOpen.status, 403);
    const frame = new URLSearchParams({ session_id: sid, run: run.run, seq: 0, sample_offset: 0, sample_rate: run.sample_rate });
    const badFrame = await fetch(base + '/api/meetings/caption-input/frame?' + frame, {
      method: 'POST', headers: { ...viewerIdentity, 'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/octet-stream' },
      body: new Uint8Array(2),
    });
    assert.equal(badFrame.status, 403);
    assert.equal((await viewer.evaluate(() => window.__captionSynth.describe())).streamsReturned, 0);
    assert.ok(!viewerRequests.some((url) => url.includes('/caption-input/') || url.endsWith('/captions/snapshot')));

    await viewer.getByRole('button', { name: '목록으로' }).first().click();
    await viewer.locator(caption).waitFor({ state: 'detached' });
    const before = captionRequestCount();
    assert.ok(before > 0);
    await viewer.waitForTimeout(1100);
    assert.equal(captionRequestCount(), before);
    await viewer.getByRole('button', { name: /합성 구분 회의/ }).click();
    await viewer.waitForFunction((id) => document.querySelector('[data-note-sid]')?.dataset.noteSid === id, other.session_id);
    assert.equal(await viewer.locator(caption).count(), 0);
    await viewer.getByRole('button', { name: '목록으로' }).first().click();
    await viewer.getByRole('button', { name: /제목 없는 회의/ }).click();
    await captionsOnViewer();

    await viewer.context().setExtraHTTPHeaders(revokedIdentity);
    await viewer.locator(caption).waitFor({ state: 'detached' });
    const deniedCount = captionRequestCount();
    await viewer.waitForTimeout(1100);
    assert.equal(captionRequestCount(), deniedCount);
    await viewer.context().setExtraHTTPHeaders(viewerIdentity);
    await viewer.reload();
    await captionsOnViewer();

    await recorder.getByRole('button', { name: '일시정지' }).click();
    await viewer.locator(caption).waitFor({ state: 'detached' });
    await recorder.getByRole('button', { name: '다시 녹음' }).click();
    await captionsOnViewer();
    await recorder.getByRole('button', { name: primaryFinish, exact: true }).click();
    const short = recorder.getByRole('group', { name: '짧은 녹음 확인' }).getByRole('button', { name: '회의록 만들기' });
    const stop = recorder.waitForResponse((response) => response.url().endsWith('/api/meetings/stop') && response.ok());
    await recorder.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    await Promise.race([stop, short.waitFor().then(() => short.click())]);
    await stop;
    await viewer.locator(caption).waitFor({ state: 'detached' });
    const recorded = await post('/verify', { sid }).then((r) => r.json());
    assert.equal(recorded.status, 'completed');
    assert.ok(recorded.seconds > 3 && recorded.chunks >= 3 && recorded.peak > 1000, JSON.stringify(recorded));
    assert.deepEqual(recorded.leftovers, []);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ viewer: 'passed', recorded, hostPid: host.pid, port }));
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

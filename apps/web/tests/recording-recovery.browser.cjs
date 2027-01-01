const assert = require('node:assert/strict');
const { spawn, execFileSync } = require('node:child_process');
const { once } = require('node:events');
const { mkdtempSync, readFileSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const path = require('node:path');
const { createInterface } = require('node:readline');
const { chromium } = require('playwright');

const repo = path.resolve(__dirname, '../../..');
const api = '/api/meetings/';
const isRecovery = type => url => new URL(url).pathname === api + 'recovery/' + type;
const outcome = (page, slug) => page.waitForResponse(response => isRecovery(slug)(response.url()));
const evidence = process.env.REALMINUTE_RECOVERY_EVIDENCE;

async function capture(page, name) {
  if (evidence) await page.screenshot({ path: path.join(evidence, name + '.png'), animations: 'disabled' });
}

async function showDeviceStates(page) {
  const summary = page.locator('section[data-notice] details > summary').filter({ hasText: /^기기별 상태$/ });
  await summary.waitFor();
  if (!await summary.evaluate(el => el.parentElement.open)) await summary.click();
  await page.locator('section[data-notice] details[open] li').first().waitFor();
}

async function open(browser, origin, principal) {
  const page = await browser.newPage({
    baseURL: origin, viewport: { width: 390, height: 850 },
    extraHTTPHeaders: { 'X-Test-User': principal },
  });
  page.setDefaultTimeout(10_000);
  await page.goto('/');
  await page.getByRole('complementary', { name: '회의 목록' }).getByText('Example meeting', { exact: true }).click();
  await showDeviceStates(page);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  return page;
}

async function playbackToEnd(audio) {
  const listen = await audio.evaluate(async el => {
    el.load();
    if (el.readyState < 1) await new Promise((resolve, reject) => {
      el.addEventListener('loadedmetadata', resolve, { once: true });
      el.addEventListener('error', reject, { once: true });
    });
    const duration = el.duration;
    el.currentTime = duration - 0.35;
    await el.play();
    await new Promise(resolve => el.addEventListener('ended', resolve, { once: true }));
    return { duration, endedAt: el.currentTime };
  });
  assert.ok(listen.duration > 3.5 && listen.duration < 6.1, JSON.stringify(listen));
  assert.ok(Math.abs(listen.duration - listen.endedAt) < 0.05, JSON.stringify(listen));
  return listen;
}

async function snapshot(page, sid) {
  const fetched = async suffix => {
    const response = await page.request.get(api + suffix);
    assert.equal(response.status(), 200, suffix);
    return response.json();
  };
  const { info, memo_lines, memo_text, memo_blocks } = await fetched('inputs?session_id=' + sid);
  const { attachments } = await fetched('attachments?session_id=' + sid);
  const attachment = await page.request.get(api + 'attachment?session_id=' + sid + '&attachment_id=example.md');
  assert.ok(attachment.ok());
  assert.match(JSON.stringify({ memo_lines, memo_text, memo_blocks }), /Demo memo survives audio recovery/);
  assert.equal(info.participants.value.text, 'Demo team: Example recorder');
  assert.deepEqual(attachments, ['inputs/attachments/example.md']);
  const content = await attachment.text();
  assert.equal(content, 'Demo attachment survives audio recovery');
  return { participants: info.participants.value, memo_lines, memo_text, memo_blocks, attachments, content };
}

async function pick(dialog, filepath) {
  const chosen = dialog.page().waitForEvent('filechooser');
  await dialog.getByRole('button', { name: /기기 녹음 파일 선택|다른 파일 선택/ }).click();
  await (await chosen).setFiles(filepath);
  await dialog.getByRole('button', { name: '파일 확인', exact: true }).click();
}

async function rights(browser, origin, sid, file) {
  const viewer = await open(browser, origin, 'viewer@example.com');
  try {
    assert.equal(await viewer.getByRole('button', { name: /녹음.*복구/ }).count(), 0);
    const denied = await viewer.request.post(api + 'recovery/analyze?' + new URLSearchParams({
      session_id: sid, track_id: sid,
    }), { data: file, headers: { 'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/octet-stream' } });
    assert.equal(denied.status(), 403);
  } finally {
    await viewer.close();
  }
  const backupOwner = await open(browser, origin, 'backup@example.com');
  try {
    assert.equal(await backupOwner.getByRole('button', { name: '본 녹음 복구' }).count(), 0);
    await backupOwner.getByRole('button', { name: '예비 녹음 1 복구', exact: true }).waitFor();
  } finally {
    await backupOwner.close();
  }
}

async function seedDevice(page, fixture, directory) {
  const data = [readFileSync(path.join(directory, 'first.webm')), readFileSync(path.join(directory, 'tail.webm'))]
    .map(chunk => [...chunk]);
  await page.evaluate(({ data, fixture }) => new Promise((resolve, reject) => {
    const request = indexedDB.open('enp-minute-outbox', 1);
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      const db = request.result;
      const tx = db.transaction(['chunks', 'jobs'], 'readwrite');
      tx.onerror = () => reject(tx.error);
      tx.oncomplete = () => { db.close(); resolve(); };
      const key = fixture.backup;
      tx.objectStore('jobs').put({
        key, origin: 'recording', sid: key, backupOf: fixture.sid, step: 'stop',
        produced: data.length, remoteFinishAt: fixture.finishAt, remoteFinishHeld: true,
      });
      data.forEach((part, seq) => tx.objectStore('chunks').put({
        sid: key, seq, capturedBefore: fixture.captured,
        blob: new Blob([new Uint8Array(part)], { type: 'audio/webm' }),
      }));
    };
  }), { data, fixture });
}

async function check(browser, origin, fixture, directory) {
  const { sid, backup } = fixture;
  const allowed = path.join(directory, 'allowed.webm');
  const unconfirmed = path.join(directory, 'unconfirmed.webm');
  const page = await open(browser, origin, 'recorder@example.com');
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const requests = { analyze: 0, apply: 0, audio: 0 };
  page.on('request', request => {
    for (const slug of Object.keys(requests)) if (isRecovery(slug)(request.url())) requests[slug]++;
  });
  const detail = async () => (await (await page.request.get(api + 'session?id=' + sid)).json()).session;
  assert.ok((await detail()).backup_sources[0].finish_pending);
  assert.deepEqual(requests, { analyze: 0, apply: 0, audio: 0 });
  const before = await snapshot(page, sid);
  const waiting = page.getByText('기기 종료 확인 · 음성 원본 확인 필요', { exact: true });
  assert.equal(await waiting.count(), 2);

  await page.getByRole('button', { name: '본 녹음 복구', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '기기 녹음 복구' });
  await dialog.getByText('Example meeting', { exact: false }).waitFor();
  await dialog.getByText('대상 녹음 · 본 녹음', { exact: false }).waitFor();
  assert.deepEqual(requests, { analyze: 0, apply: 0, audio: 0 }, 'opening recovery must not fetch or upload media');

  await pick(dialog, path.join(directory, 'other.webm'));
  await dialog.getByText(/파일의 앞부분이 다릅니다/).waitFor();
  assert.equal(await dialog.getByRole('button', { name: '이 녹음에 적용' }).count(), 0);

  await pick(dialog, unconfirmed);
  await dialog.getByText(/종료 전에 녹음됐는지 확인할 수 없어/).waitFor();
  assert.equal(await dialog.getByRole('button', { name: '이 녹음에 적용' }).count(), 0);
  await capture(page, 'capture-unconfirmed');
  await playbackToEnd(dialog.getByLabel('복구 후보 미리 듣기'));
  const download = await Promise.all([
    page.waitForEvent('download'), dialog.getByRole('link', { name: '올린 원본 내려받기' }).click(),
  ]).then(([item]) => item);
  assert.deepEqual(readFileSync(await download.path()), readFileSync(unconfirmed));
  assert.equal((await detail()).device_recovery, null);

  const analyzeRoute = url => isRecovery('analyze')(url.href);
  let releaseAnalysis;
  const heldAnalysis = new Promise(resolve => { releaseAnalysis = resolve; });
  await page.route(analyzeRoute, async route => { await heldAnalysis; await route.abort().catch(() => {}); }, { times: 1 });
  const started = page.waitForRequest(request => isRecovery('analyze')(request.url()));
  const interrupted = page.waitForEvent('requestfailed', request => isRecovery('analyze')(request.url()));
  try {
    await pick(dialog, allowed);
    await started;
    await dialog.getByRole('button', { name: '응답 기다리기 중단' }).click();
    await dialog.getByRole('alert').getByText(/파일 확인을 중단했습니다/).waitFor();
  } finally {
    releaseAnalysis();
  }
  await interrupted;
  await dialog.getByRole('button', { name: '파일 확인', exact: true }).click();
  await dialog.getByText('파일 전체가 서버의 수신 기록과 일치합니다.').waitFor();
  const apply = dialog.getByRole('button', { name: '이 녹음에 적용' });
  assert.ok(await apply.isDisabled(), 'an eligible file still requires confirmation');
  await dialog.getByRole('checkbox').check();

  await page.route(url => isRecovery('apply')(url.href), route => route.abort('internetdisconnected'), { times: 1 });
  await apply.click();
  await dialog.getByRole('alert').getByText(/연결/).waitFor();
  assert.equal((await detail()).device_recovery, null);
  const applied = outcome(page, 'apply');
  const normalPlayback = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === api + 'audio' && url.searchParams.has('recovery');
  });
  await apply.click();
  const reply = await applied;
  assert.equal(reply.status(), 200);
  assert.equal(new URL((await normalPlayback).url()).searchParams.get('recovery'), reply.request().postDataJSON().candidate_id);
  await dialog.getByText('이 녹음에 복구한 음성을 보관했습니다.').waitFor();
  await dialog.getByRole('button', { name: '닫기' }).click();
  await page.reload();
  await showDeviceStates(page);
  await page.getByText('음성 보관 완료', { exact: true }).waitFor();
  assert.equal(await waiting.count(), 1);
  const attendees = page.getByRole('textbox', { name: '참석자', exact: true });
  assert.equal(await attendees.inputValue(), 'Demo team: Example recorder');
  assert.ok((await detail()).backup_sources[0].finish_pending);
  assert.deepEqual(await snapshot(page, sid), before);
  await capture(page, 'capture-device-status');
  await page.getByRole('button', { name: '본 녹음 복구 결과 보기' }).click();
  const played = await playbackToEnd(dialog.getByLabel('보관된 복구 음성'));
  const saved = await page.request.get(api + 'recovery/audio?' + new URLSearchParams({ session_id: sid, track_id: sid, kind: 'saved' }));
  const audio = execFileSync('ffmpeg', ['-v', 'error', '-i', 'pipe:0', '-ss', '3.5', '-t', '0.3', '-ar', '8000',
    '-f', 's16le', 'pipe:1'], { input: await saved.body() });
  let crossings = 0;
  for (let i = 2; i + 1 < audio.length; i += 2) if (audio.readInt16LE(i - 2) <= 0 && audio.readInt16LE(i) > 0) crossings++;
  assert.ok(Math.abs(crossings / 0.3 - 880) < 10, 'the saved tail must match the final 880 Hz marker');
  console.log('Recovered main tail ended at', played.endedAt, 'seconds, decoded marker Hz', crossings / 0.3);

  assert.deepEqual(errors, []);
  assert.equal(requests.analyze, 4, 'one request per analysis attempt, including the interrupted attempt');
  assert.equal(requests.apply, 2, 'one request per explicit apply, including the interrupted attempt');
  console.log('Recovery request counts', JSON.stringify(requests));
  await page.close();

  const device = await open(browser, origin, 'backup@example.com');
  await device.getByRole('button', { name: '예비 녹음 1 복구', exact: true }).click();
  const deviceDialog = device.getByRole('dialog', { name: '기기 녹음 복구' });
  await seedDevice(device, fixture, directory);
  await deviceDialog.getByRole('button', { name: '이 기기 사본 가져오기' }).click();
  const deviceDownload = device.waitForEvent('download');
  await deviceDialog.getByRole('button', { name: '기기 원본 내보내기' }).click();
  assert.deepEqual(readFileSync(await (await deviceDownload).path()), readFileSync(allowed));
  const deviceAnalysis = outcome(device, 'analyze');
  await deviceDialog.getByRole('button', { name: '파일 확인', exact: true }).click();
  const bound = await deviceAnalysis;
  await deviceDialog.getByText('파일 전체가 종료 전에 녹음된 범위임을 확인했습니다.').waitFor();
  const q = new URL(bound.url()).searchParams;
  assert.equal(q.get('track_id'), backup);
  assert.equal(q.get('captured_before'), fixture.captured);
  assert.equal(q.get('finish_at'), fixture.finishAt);
  assert.match(q.get('export_sha256'), /^[0-9a-f]{64}$/);
  await deviceDialog.getByText('회의 소유자만 복구 음성을 적용할 수 있습니다.').waitFor();
  assert.equal(await deviceDialog.getByRole('button', { name: '이 녹음에 적용' }).count(), 0);
  await device.close();
}

async function main() {
  const directory = mkdtempSync(path.join(tmpdir(), 'recording-recovery-'));
  const host = spawn('python3', [path.join(repo, 'server/tests/recording_recovery_browser_host.py'), directory], {
    env: { PATH: process.env.PATH, HOME: directory, XDG_DATA_HOME: directory, PYTHONPATH: path.join(repo, 'server/src'),
      PYTHONDONTWRITEBYTECODE: '1', MINUTES_PRETRANSCRIBE: '0', LANG: 'C.UTF-8' },
    stdio: ['pipe', 'pipe', 'inherit'],
  });
  const lines = createInterface({ input: host.stdout });
  const exited = once(host, 'close');
  let browser;
  try {
    const [line] = await Promise.race([
      once(lines, 'line', { signal: AbortSignal.timeout(15_000) }),
      exited.then(([code]) => { throw new Error('Recovery host exited before startup: ' + code); }),
    ]);
    const fixture = JSON.parse(line);
    const origin = 'http://127.0.0.1:' + fixture.port;
    console.log('Owned recovery host PID', host.pid, 'port', fixture.port);
    browser = await chromium.launch({ args: ['--disable-audio-output'] });
    await rights(browser, origin, fixture.sid, readFileSync(path.join(directory, 'allowed.webm')));
    await check(browser, origin, fixture, directory);
  } finally {
    try {
      await browser?.close();
    } finally {
      host.stdin.end();
      const deadline = setTimeout(() => host.kill('SIGKILL'), 5000);
      try {
        const [code, signal] = await exited;
        console.log('Owned recovery host PID', host.pid, 'exit', code, 'signal', signal);
        assert.equal(code, 0, 'Recovery host must exit cleanly');
        if (host.pid) assert.throws(() => process.kill(host.pid, 0), { code: 'ESRCH' });
      } finally {
        clearTimeout(deadline);
        lines.close();
        rmSync(directory, { recursive: true, force: true });
      }
    }
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawn } = require('node:child_process');
const { once } = require('node:events');
const { chromium } = require('playwright');

const repo = path.resolve(__dirname, '../../..');
const duration = Number(process.env.RM_OFFLINE_SECONDS ?? 1200);
const onlineStart = process.env.RM_OFFLINE_ONLINE_START === '1';
const simulateFailures = process.env.RM_OFFLINE_HOLD_PROOF === '1';
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const state = (name, details = {}) => console.log(JSON.stringify({ name, ...details, at: new Date().toISOString() }));

async function until(fn, label, timeout = 30000) {
  const end = Date.now() + timeout;
  do {
    const result = await fn();
    if (result) return result;
    await delay(250);
  } while (Date.now() < end);
  throw new Error(label);
}

function marker(hz) {
  const audio = execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi',
    '-i', `sine=frequency=${hz}:sample_rate=16000:duration=1.6`, '-ac', '1', '-f', 'wav', 'pipe:1']);
  return audio.toString('base64');
}

function tones(file, hz) {
  const pcm = execFileSync('ffmpeg', ['-v', 'error', '-i', file, '-ac', '1', '-ar', '8000', '-f', 's16le', 'pipe:1'],
    { maxBuffer: 128 * 1024 * 1024 });
  const seconds = pcm.length / 16000;
  const offsets = [[0, 6], [seconds * 0.4, seconds * 0.75], [Math.max(0, seconds - 5), seconds]];
  const points = offsets.map(([from, to], index) => {
    let best = 0;
    for (let i = Math.floor(from * 8000); i < Math.min(to * 8000, pcm.length / 2 - 4000); i += 1000) {
      let real = 0;
      let imaginary = 0;
      for (let j = 0; j < 4000; j++) {
        const angle = 2 * Math.PI * hz[index] * j / 8000;
        const amplitude = pcm.readInt16LE(2 * (i + j));
        real += amplitude * Math.cos(angle);
        imaginary += amplitude * Math.sin(angle);
      }
      best = Math.max(best, Math.hypot(real, imaginary) / 4000);
    }
    return Math.round(best);
  });
  assert(points.every((value) => value > 300), `${file} loses a marker: ${JSON.stringify(points)}`);
  const pts = execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', file],
    { encoding: 'utf-8', maxBuffer: 32 * 1024 * 1024 })
    .trim().split('\n').filter(Boolean).map((line) => Number(line.split(',')[0]));
  assert(pts.length > 0 && pts.every((time, index) => Number.isFinite(time) && (index === 0 || time >= pts[index - 1])));
  return { seconds, markerAmplitudes: points, markerFrequencies: hz, monotonicPackets: pts.length };
}

function dbState(page) {
  return page.evaluate(() => new Promise((resolve, reject) => {
    const req = indexedDB.open('enp-minute-outbox', 1);
    req.onerror = () => reject(req.error);
    req.onsuccess = () => {
      const db = req.result;
      const tx = db.transaction(['jobs', 'chunks'], 'readonly');
      const jobs = tx.objectStore('jobs').getAll();
      const chunks = tx.objectStore('chunks').getAll();
      tx.oncomplete = () => {
        resolve({ jobs: jobs.result.map((j) => ({ key: j.key, sid: j.sid, step: j.step, produced: j.produced })),
          chunks: chunks.result.map((c) => ({ key: c.sid, seq: c.seq, size: c.blob.size })) });
        db.close();
      };
    };
  }));
}

async function reportConnected(page) {
  const session = await page.context().newCDPSession(page);
  await session.send('Network.overrideNetworkState', {
    offline: false, latency: 0, downloadThroughput: 1000000, uploadThroughput: 1000000, connectionType: 'wifi',
  });
}

async function finish(page) {
  await page.getByRole('button', { name: '마치기', exact: true }).first().click();
  await page.getByRole('dialog', { name: '녹음을 마칠까요?' })
    .getByRole('button', { name: '마치기', exact: true }).click();
}

(async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-offline-recording-'));
  let ctx;
  const py = process.env.RM_OFFLINE_PYTHON ?? 'python3';
  const host = spawn(py, [path.join(repo, 'server/tests/offline_recording_browser_host.py'),
    path.join(repo, 'apps/web/dist'), path.join(root, 'recordings')], {
    env: { ...process.env, PYTHONPATH: path.join(repo, 'server/src') }, stdio: ['ignore', 'pipe', 'inherit'],
  });
  const port = await Promise.race([
    once(host.stdout, 'data').then(([buf]) => JSON.parse(buf.toString()).port),
    once(host, 'exit').then(([code]) => { throw new Error('host exit ' + code); }),
  ]);
  const origin = 'http://127.0.0.1:' + port;
  const upstreamOffline = path.join(root, 'upstream-offline');
  const disconnect = async () => {
    fs.writeFileSync(upstreamOffline, '');
    await ctx.setOffline(true);
    return performance.now();
  };
  let retained = false;
  process.once("SIGTERM", () => void ctx?.close());
  try {
    const markers = [marker(617), marker(947), marker(1381)];
    const startBrowser = () => chromium.launchPersistentContext(path.join(root, 'browser'), {
      headless: true, args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'],
      viewport: { width: 1120, height: 800 },
    });
    ctx = await startBrowser();
    await ctx.addInitScript((clips) => {
      let audio, tone;
      const put = IDBObjectStore.prototype.put;
      IDBObjectStore.prototype.put = function (value, ...args) {
        if (this.name === 'chunks' && window.__synthStorageFull) throw new DOMException('Synthetic quota', 'QuotaExceededError');
        return put.call(this, value, ...args);
      };
      let live = [];
      let opens = 0;
      navigator.mediaDevices.getUserMedia = async () => {
        opens++;
        if (!audio) {
          audio = new AudioContext();
          tone = audio.createOscillator();
          const volume = audio.createGain();
          volume.gain.value = 0.012;
          tone.frequency.value = 191;
          tone.connect(volume);
          tone.start();
          tone = volume;
        }
        const output = audio.createMediaStreamDestination();
        tone.connect(output);
        live.push(output);
        window.__synthOpens = opens;
        return output.stream;
      };
      window.__synthRestart = () => live.at(-1).stream.getAudioTracks()[0].dispatchEvent(new Event('ended'));
      window.__synthMarker = async (index) => {
        const bytes = Uint8Array.from(atob(clips[index]), (c) => c.charCodeAt(0));
        const clip = await audio.decodeAudioData(bytes.buffer);
        const source = audio.createBufferSource();
        source.buffer = clip;
        source.connect(live.at(-1));
        source.start();
      };
    }, markers);
    const page = ctx.pages()[0];
    page.on('pageerror', (error) => state('pageerror', { message: error.message }));
    await reportConnected(page);
    await page.goto(origin + '/test-login');
    await page.locator('[data-record-start]').waitFor();
    await until(() => page.evaluate(async () => navigator.serviceWorker.controller &&
      !!(await caches.match('/api/meetings/offline-shell'))), 'offline app was not prepared');
    const scopes = await page.evaluate(() => Promise.all(['/meetings', '/', '/admin'].map(async route =>
      (await navigator.serviceWorker.getRegistration(route))?.scope ?? null)));
    assert.deepEqual(scopes, [origin + '/', origin + '/', origin + '/']);
    const auth = (await ctx.cookies()).find((cookie) => cookie.name === 'offline-test');
    assert.equal(auth?.httpOnly, true);
    let offlineAt;
    if (!onlineStart) {
      offlineAt = await disconnect();
      await assert.rejects(ctx.request.get(origin + '/meetings', { timeout: 5000 }));
      const meeting = await page.reload();
      assert.equal(meeting?.status(), 200);
      assert.ok(meeting.fromServiceWorker());
      assert.equal(await page.locator('#app').getAttribute('data-device-offline'), '1');
      await page.getByText('오프라인 모드', { exact: true }).waitFor();
      const trailingSlash = await page.goto(origin + '/meetings/');
      assert.equal(trailingSlash?.status(), 200);
      assert.ok(trailingSlash.fromServiceWorker());
      assert.equal(await page.locator('#app').getAttribute('data-device-offline'), '1');
      await page.getByText('오프라인 모드', { exact: true }).waitFor();
    }
    await page.locator('[data-record-start]').click();
    await until(() => page.evaluate(() => window.__synthOpens === 1), 'microphone did not open');
    await delay(1300);
    await page.evaluate(() => window.__synthMarker(0));
    const { jobs } = await until(async () => {
      const stored = await dbState(page);
      return stored.chunks.length && stored;
    }, 'first audio not persisted');
    assert.equal(jobs.length, 1);
    let alreadyReceived = [];
    if (onlineStart) {
      assert(jobs[0].sid);
      alreadyReceived = await until(async () => {
        const found = await ctx.request.get(origin + '/api/meetings/session?device_receipts=1&id=' + encodeURIComponent(jobs[0].sid));
        const seqs = Object.keys((await found.json()).receipts ?? {});
        return seqs.length ? seqs : false;
      }, 'online recording sent no receipts');
      offlineAt = await disconnect();
      await page.getByText('오프라인 모드', { exact: true }).waitFor();
    } else assert.equal(jobs[0].sid, null);
    const key = jobs[0].key;
    state('offline start and committed IndexedDB', { key, root, port, duration });
    const recordingAt = performance.now();
    const mid = Math.max(5, duration / 2);
    if (simulateFailures) {
      await page.evaluate(() => { window.__synthStorageFull = true; });
      await page.getByText(/이 기기에 녹음을 보관하지 못하고 있습니다/).first().waitFor();
      const failed = await dbState(page);
      assert.equal(failed.jobs[0].produced, failed.chunks.length);
      await page.evaluate(() => { window.__synthStorageFull = false; });
      await page.getByText(/이 기기에 녹음을 보관하지 못하고 있습니다/).first().waitFor({ state: 'hidden' });
      state('quota failure distinguished and recovered');
    }
    await delay(Math.max(0, recordingAt + mid * 1000 - performance.now()));
    await page.evaluate(() => window.__synthRestart());
    await until(() => page.evaluate(() => window.__synthOpens >= 2), 'recorder never restarted');
    await delay(1500);
    await page.evaluate(() => window.__synthMarker(1));
    const session = await ctx.newCDPSession(page);
    await session.send('Page.setWebLifecycleState', { state: 'frozen' });
    await delay(5000);
    await session.send('Page.setWebLifecycleState', { state: 'active' });
    state('browser freeze and recorder restart', { opens: await page.evaluate(() => window.__synthOpens) });
    await delay(Math.max(0, recordingAt + duration * 1000 - performance.now() - 3000));
    await page.evaluate(() => window.__synthMarker(2));
    await delay(1800);
    await finish(page);
    const stopped = await until(async () => {
      const stored = await dbState(page);
      return stored.jobs[0]?.step === 'chunks' && stored;
    }, 'finish was not persisted');
    assert.equal(stopped.jobs[0].key, key);
    assert.equal(stopped.chunks.length, stopped.jobs[0].produced);
    assert(stopped.chunks.every((part, seq) => part.seq === seq && part.key === key && part.size > 0));
    if (performance.now() - offlineAt < duration * 1000) await delay(duration * 1000 - (performance.now() - offlineAt));
    state('finished while disconnected', { elapsedMs: performance.now() - offlineAt, chunks: stopped.chunks.length });
    const downloadPromise = page.waitForEvent('download');
    await page.getByRole('button', { name: '음성 파일 저장', exact: true }).first().click();
    const exported = await downloadPromise;
    const deviceFile = path.join(root, 'device.webm');
    await exported.saveAs(deviceFile);
    const hz = [617, 947, 1381];
    state('device decoded', tones(deviceFile, hz));
    await ctx.close();
    ctx = await startBrowser();
    await ctx.setOffline(true);
    const resumed = await ctx.newPage();
    resumed.on('pageerror', (error) => state('pageerror', { message: error.message }));
    await resumed.goto(origin + '/meetings');
    assert.equal(await resumed.locator('#app').getAttribute('data-device-offline'), '1');
    assert.equal((await dbState(resumed)).jobs[0].key, key);
    await resumed.getByRole('button', { name: '음성 파일 저장', exact: true }).first().waitFor();
    state('closed and relaunched browser while offline', { key });
    assert.equal((await ctx.cookies()).find((cookie) => cookie.name === 'offline-test')?.value, 'synth');
    const replayedSeqs = [];
    resumed.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname === '/api/meetings/chunk') replayedSeqs.push(url.searchParams.get('seq'));
    });
    if (simulateFailures) fs.writeFileSync(path.join(root, 'withhold-proof'), '');
    resumed.on('response', (response) => {
      if (/\/api\/meetings\/(start|stop|session\?id=.*device_receipts)/.test(response.url())) {
        state('sync response', { url: response.url(), status: response.status() });
      }
    });
    fs.rmSync(upstreamOffline);
    await ctx.setOffline(false);
    await reportConnected(resumed);
    const list = async () => (await (await ctx.request.get(origin + '/api/meetings/sessions')).json()).sessions;
    const row = await until(async () => (await list())?.find((s) => s.status === 'completed'),
      'server did not finish the session', 180000);
    if (simulateFailures) {
      await until(() => fs.existsSync(path.join(root, 'proof-attempted')), 'proof was not requested');
      const unconfirmed = await dbState(resumed);
      assert.equal(unconfirmed.jobs.length, 1);
      assert.equal(unconfirmed.chunks.length, stopped.chunks.length);
      await resumed.getByRole('button', { name: '음성 파일 저장', exact: true }).first().waitFor();
      await delay(500);
      fs.rmSync(path.join(root, 'withhold-proof'));
      await resumed.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      state('unconfirmed server copy kept; rendering again triggers proof', { chunks: unconfirmed.chunks.length });
    }
    await until(async () => (await dbState(resumed)).jobs.length === 0, 'local job was not verified and released', 90000);
    if (onlineStart) {
      assert(alreadyReceived.length);
      assert(replayedSeqs.length);
      assert(!replayedSeqs.some((seq) => alreadyReceived.includes(seq)), JSON.stringify({ alreadyReceived, replayedSeqs }));
      state('replayed missing sequences only', { prior: alreadyReceived.length, replayed: new Set(replayedSeqs).size });
    }
    assert.deepEqual((await dbState(resumed)).chunks, []);
    assert.equal((await list()).length, 1);
    const proof = await (await ctx.request.get(origin + '/api/meetings/session?device_receipts=1&verify=1&id=' +
      encodeURIComponent(row.session_id))).json();
    assert.equal(proof.complete, true);
    assert.equal(Object.keys(proof.receipts).length, stopped.chunks.length);
    const serverFile = path.join(root, 'server.webm');
    const raw = path.join(root, 'recordings', row.session_id);
    const joined = path.join(raw, 'derived', 'audio.joined.webm');
    assert(fs.existsSync(joined), 'server did not join recorder segments');
    fs.copyFileSync(joined, serverFile);
    state('server decoded and confirmed', { sid: row.session_id, chunks: Object.keys(proof.receipts).length,
      ...tones(serverFile, hz) });
    state('pass', { root });
    retained = true;
  } finally {
    await ctx?.close();
    const exited = once(host, 'exit');
    host.kill('SIGTERM');
    const [code, sig] = await exited;
    state('owned host stopped', { port, pid: host.pid, code, sig });
    if (!retained) state('failed, synthetic evidence kept', { root });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

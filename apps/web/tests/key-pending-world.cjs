const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');
const { createHash } = require('node:crypto');

const KEY = { ok: true, enabled: true, url: ORIGIN, key: 'example-late-key', expires_at: 4102444800, record: true };
const CLOUD_SESSION = 'example-cloud-session';
const OFFLINE_SHELL = '<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run" data-offline="1"></div><script type="module" src="/meetings-app.js"></script></html>';

function cloudWorker(world) {
  const parts = new Map();
  const w = { parts, log: [], seal: null, start: null };
  const receipts = {};
  const receive = (seq, buf) => { receipts[seq] = { len: buf.length, sha: createHash('sha256').update(buf).digest('hex') }; };
  w.receipts = receipts;
  w.route = async (route) => {
    const request = route.request();
    const rest = new URL(request.url()).pathname.slice('/intake/v1/items/'.length).split('/').slice(1);
    const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    const entry = `${request.method()} ${rest.join('/') || 'item'}`;
    w.log.push(entry);
    if (request.headers().authorization !== `Intake ${KEY.key}`) return json({ ok: false, block: 'intake-key' }, 401);
    if (request.method() === 'GET' && rest.length === 0) {
      const bytes = [...parts.values()].reduce((a, b) => a + b, 0);
      return json({ ok: true, parts: [...parts.keys()].sort((a, b) => a - b), bytes, sealed: !!w.seal,
        ...(w.seal ? { done: true, session_id: CLOUD_SESSION } : {}) });
    }
    if (w.seal && request.method() !== 'GET') return json({ ok: false, block: 'done' }, 409);
    if (request.method() === 'PUT' && rest[0] === 'start') {
      w.start = request.postDataJSON();
      return json({ ok: true });
    }
    if (request.method() === 'PUT' && rest[0] === 'parts' && rest.length === 2) {
      parts.set(Number(rest[1]), request.postDataBuffer().length);
      receive(Number(rest[1]), request.postDataBuffer());
      return json({ ok: true });
    }
    if (request.method() === 'PUT' && rest[0] === 'parts') {
      const buf = request.postDataBuffer();
      for (let at = 0; at < buf.length;) {
        const seq = buf.readUInt32BE(at), len = buf.readUInt32BE(at + 4);
        parts.set(seq, len);
        receive(seq, buf.subarray(at + 8, at + 8 + len));
        at += 8 + len;
      }
      return json({ ok: true });
    }
    if (request.method() === 'POST' && rest[0] === 'seal') {
      const body = request.postDataJSON();
      const missing = [];
      for (let i = 0; i < body.parts; i++) if (!parts.has(i)) missing.push(i);
      const extra = [...parts.keys()].filter((seq) => seq >= body.parts);
      if (body.parts < 1 || missing.length || extra.length) return json({ ok: false, block: 'parts-missing', missing, extra }, 409);
      w.seal = body;
      world.sessions.set(CLOUD_SESSION, { session_id: CLOUD_SESSION, title: 'Example cloud meeting', status: 'completed', status_bucket: 'active',
        owner: 'owner@example.com', owner_name: 'Example Owner', note_revision: 'r1', duration_seconds: 5 });
      return json({ ok: true, sealed: true });
    }
    return json({ ok: true });
  };
  return w;
}

async function keyPendingWorld(context, { keyReply = () => KEY, originDown = false, cloudShellWhileDown = true } = {}) {
  await context.addInitScript(() => Object.defineProperty(navigator, 'onLine', { get: () => true }));
  if (cloudShellWhileDown) await context.addInitScript(() => localStorage.setItem('realminute:device-recording-principal', 'a'.repeat(64)));
  const world = meetingWorld({ finished: [] });
  const net = { serverUp: false, keyCalls: 0, starts: 0 };
  const worker = cloudWorker(world);
  await context.route('**/*', (route) => world.http(route));
  await context.route('**/api/**', (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!net.serverUp && originDown) {
      return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ ok: false, block: 'origin-down', error: 'origin down' }) });
    }
    if (!net.serverUp) return route.abort('connectionrefused');
    if (path.endsWith('/start') && !route.request().postDataJSON()?.prepare) net.starts++;
    if (path.endsWith('/intake-key')) {
      net.keyCalls++;
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(keyReply()) });
    }
    return route.fallback();
  });
  await context.route('**/intake/v1/items/**', worker.route);
  await context.route('**/api/meetings/session?*device_receipts=*', (route) => (!net.serverUp || !worker.seal
    ? route.fallback() : route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, complete: true, receipts: worker.receipts }) })));
  await context.route(ORIGIN + '/', (route) => (net.serverUp || !cloudShellWhileDown
    ? route.fallback() : route.fulfill({ contentType: 'text/html', body: OFFLINE_SHELL })));
  await context.routeWebSocket('**/api/meetings/ws**', (ws) => {
    if (!net.serverUp) { ws.close(); return; }
    world.socket(ws);
  });
  return { world, net, worker };
}

function outboxCounts(page) {
  return page.evaluate(() => new Promise((resolve, reject) => {
    const req = indexedDB.open('enp-minute-outbox', 1);
    req.onupgradeneeded = () => {
      req.result.createObjectStore('chunks', { keyPath: ['sid', 'seq'] });
      req.result.createObjectStore('jobs', { keyPath: 'key' });
    };
    req.onerror = () => reject(req.error);
    req.onsuccess = () => {
      const tx = req.result.transaction(['chunks', 'jobs'], 'readonly');
      const chunks = tx.objectStore('chunks').count();
      const jobs = tx.objectStore('jobs').getAll();
      tx.oncomplete = () => {
        resolve({ chunks: chunks.result, jobs: jobs.result.length, routes: jobs.result.map((j) => (j.cloudStart ? 'cloud' : 'direct')) });
        req.result.close();
      };
    };
  }));
}

async function until(page, check, timeoutMs, what) {
  const end = Date.now() + timeoutMs;
  for (;;) {
    if (await check()) return;
    if (Date.now() > end) throw new Error(`timed out waiting: ${what}`);
    await page.waitForTimeout(250);
  }
}

function assertCloudOrder(assert, log, seal) {
  const sends = log.filter((e) => !e.startsWith('GET'));
  const firstStart = sends.findIndex((e) => e === 'PUT start');
  const partIdx = sends.map((e, i) => (e.startsWith('PUT parts') ? i : -1)).filter((i) => i >= 0);
  const sealIdx = sends.indexOf('POST seal');
  assert.ok(firstStart >= 0, `start info reached the cloud: ${log}`);
  assert.ok(partIdx.length > 0, `parts reached the cloud: ${log}`);
  assert.ok(firstStart < partIdx[0], `start info went before the first part: ${log}`);
  assert.ok(sealIdx > partIdx.at(-1), `the seal went after the last part: ${log}`);
  assert.ok(seal && seal.parts >= 1, 'the cloud accepted the seal');
}

module.exports = { keyPendingWorld, outboxCounts, until, assertCloudOrder, KEY, ORIGIN };

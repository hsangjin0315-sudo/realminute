const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const ID = 'example-cloud-item-842';
const size = (seq) => 100 + seq;

function worker(held, { ignoresDeclaration = false, forgetsFirstPutOf = [] } = {}) {
  const parts = new Map(held.map((seq) => [seq, size(seq)]));
  const dropping = new Set(forgetsFirstPutOf);
  const keep = (seq, len) => (dropping.delete(seq) ? undefined : parts.set(seq, len));
  const w = { parts, seals: [], accepted: null };
  w.route = async (route) => {
    const request = route.request();
    const rest = new URL(request.url()).pathname.slice('/intake/v1/items/'.length).split('/').slice(1);
    const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    if (request.method() === 'GET' && rest.length === 0) {
      const bytes = [...parts.values()].reduce((a, b) => a + b, 0);
      return json({ ok: true, parts: [...parts.keys()].sort((a, b) => a - b), bytes, sealed: !!w.accepted, ...(w.accepted ? { done: true } : {}) });
    }
    if (request.method() === 'PUT' && rest[0] === 'parts' && rest.length === 2) {
      keep(Number(rest[1]), request.postDataBuffer().length);
      return json({ ok: true });
    }
    if (request.method() === 'PUT' && rest[0] === 'parts') {
      const buf = request.postDataBuffer();
      for (let at = 0; at < buf.length;) {
        const seq = buf.readUInt32BE(at), len = buf.readUInt32BE(at + 4);
        keep(seq, len);
        at += 8 + len;
      }
      return json({ ok: true });
    }
    if (request.method() === 'POST' && rest[0] === 'seal') {
      const body = request.postDataJSON();
      w.seals.push({ parts: body.parts, bytes: body.bytes, ...(body.unrecoverable_chunks ? { lost: body.unrecoverable_chunks } : {}) });
      if (w.accepted) return json({ ok: true, sealed: true, again: true });
      if (!Number.isInteger(body.parts) || body.parts < 1 || !Number.isInteger(body.bytes) || body.bytes < 1) {
        return json({ ok: false, block: 'bad-seal', error: '봉인 형식이 올바르지 않습니다.' }, 400);
      }
      const lost = new Set(ignoresDeclaration ? [] : body.unrecoverable_chunks ?? []);
      if ([...lost].some((seq) => !Number.isInteger(seq) || seq < 0 || seq >= body.parts)) {
        return json({ ok: false, block: 'bad-seal', error: '봉인 형식이 올바르지 않습니다.' }, 400);
      }
      const missing = [], extra = [...parts.keys()].filter((seq) => seq >= body.parts);
      const held = [...parts.keys()].filter((seq) => lost.has(seq));
      for (let i = 0; i < body.parts; i++) if (!parts.has(i) && !lost.has(i)) missing.push(i);
      if (missing.length || extra.length || held.length) {
        return json({ ok: false, block: 'parts-missing', error: '빠진 음성이 있어 녹음을 마치지 못했습니다.', missing, extra, ...(held.length ? { held } : {}) }, 409);
      }
      const total = [...parts.entries()].filter(([seq]) => seq < body.parts).reduce((n, [, b]) => n + b, 0);
      if (total !== body.bytes) return json({ ok: false, block: 'bytes-mismatch', error: '받은 크기가 맞지 않아 녹음을 마치지 못했습니다.', bytes: total }, 409);
      w.accepted = { parts: body.parts, bytes: body.bytes, ...(lost.size ? { lost: [...lost] } : {}) };
      return json({ ok: true, sealed: true });
    }
    return json({ ok: true });
  };
  return w;
}

async function seed(page, job, retained) {
  await page.evaluate(async ({ job, retained, sizes }) => {
    const db = await new Promise((resolve, reject) => {
      const req = indexedDB.open('enp-minute-outbox', 1);
      req.onupgradeneeded = () => {
        req.result.createObjectStore('chunks', { keyPath: ['sid', 'seq'] });
        req.result.createObjectStore('jobs', { keyPath: 'key' });
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
    await new Promise((resolve, reject) => {
      const tx = db.transaction(['chunks', 'jobs'], 'readwrite');
      for (const seq of retained) tx.objectStore('chunks').put({ sid: job.key, seq, blob: new Blob([new Uint8Array(sizes[seq]).fill(seq)]) });
      tx.objectStore('jobs').put({ ...job, updatedAt: Date.now() - 120000 });
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error);
    });
    db.close();
  }, { job, retained, sizes: Object.fromEntries(retained.map((seq) => [seq, size(seq)])) });
}

async function storedJob(page) {
  return page.evaluate((key) => new Promise((resolve) => {
    const req = indexedDB.open('enp-minute-outbox', 1);
    req.onsuccess = () => {
      const get = req.result.transaction('jobs', 'readonly').objectStore('jobs').get(key);
      get.onsuccess = () => { resolve(get.result ?? null); req.result.close(); };
    };
  }), ID);
}

async function killedRecording(browser, { held, retained, produced, ...rule }) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const world = meetingWorld({ finished: [], intake: true });
  await world.install(context);
  const w = worker(held, rule);
  await context.route('**/intake/v1/items/**', w.route);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto(ORIGIN + '/');
  await page.getByRole('button', { name: '녹음 시작', exact: true }).waitFor();
  const bytes = Array.from({ length: produced }, (_, seq) => size(seq)).reduce((a, b) => a + b, 0);
  await seed(page, {
    key: ID, origin: 'recording', sid: null, step: 'recording', produced, elapsedSec: produced, bytes,
    stopBody: {}, forceShort: false, extraPaths: [], attachments: [], cloudStart: { title: 'Example cloud meeting' },
  }, retained);
  await page.reload();
  return { context, page, w, errors };
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const lag = await killedRecording(browser, { held: [0, 1, 2, 3, 4], retained: [0, 1, 2], produced: 2 });
    for (let i = 0; i < 200 && !lag.w.accepted && !lag.w.seals.length; i++) await lag.page.waitForTimeout(100);
    for (let i = 0; i < 30 && !lag.w.accepted; i++) await lag.page.waitForTimeout(100);
    const held = [0, 1, 2, 3, 4].reduce((n, seq) => n + size(seq), 0);
    assert.deepEqual(lag.w.seals[0], { parts: 5, bytes: held }, `the first seal carries what the cloud holds, got ${JSON.stringify(lag.w.seals)}`);
    assert.deepEqual(lag.w.accepted, { parts: 5, bytes: held }, 'the cloud accepts the seal');
    for (let i = 0; i < 100 && await storedJob(lag.page); i++) await lag.page.waitForTimeout(100);
    assert.equal(await storedJob(lag.page), null, 'the device job completes and leaves the outbox');
    assert.deepEqual(lag.errors, [], 'no page errors');
    await lag.context.close();

    const cloudBytes = (seqs) => seqs.reduce((n, seq) => n + size(seq), 0);
    const hole = await killedRecording(browser, { held: [0, 2, 3], retained: [0], produced: 1 });
    for (let i = 0; i < 200 && !hole.w.accepted; i++) await hole.page.waitForTimeout(100);
    assert.deepEqual(hole.w.seals, [{ parts: 4, bytes: cloudBytes([0, 2, 3]) }, { parts: 4, bytes: cloudBytes([0, 2, 3]), lost: [1] }],
      `part 1 is in no copy, so the second seal declares it, got ${JSON.stringify(hole.w.seals)}`);
    assert.deepEqual(hole.w.accepted, { parts: 4, bytes: cloudBytes([0, 2, 3]), lost: [1] }, 'the cloud accepts the declared seal');
    for (let i = 0; i < 100 && await storedJob(hole.page); i++) await hole.page.waitForTimeout(100);
    assert.equal(await storedJob(hole.page), null, 'the recording finishes and leaves the outbox');
    assert.deepEqual(hole.errors, [], 'no page errors');
    await hole.context.close();

    const old = await killedRecording(browser, { held: [0, 2, 3], retained: [0], produced: 1, ignoresDeclaration: true });
    for (let i = 0; i < 200 && old.w.seals.length < 2; i++) await old.page.waitForTimeout(100);
    await old.page.waitForTimeout(1000);
    assert.deepEqual(old.w.seals.map((x) => x.lost ?? []), [[], [1]], `an older Worker gets one declared seal, got ${JSON.stringify(old.w.seals)}`);
    assert.equal(old.w.accepted, null, 'an older Worker refuses as before');
    assert.equal((await storedJob(old.page))?.produced, 4, 'the device keeps its job, now with the cloud count');
    assert.deepEqual(old.errors, [], 'no page errors');
    await old.context.close();

    const kept = await killedRecording(browser, { held: [0, 2, 3], retained: [0, 1], produced: 2, forgetsFirstPutOf: [1] });
    for (let i = 0; i < 200 && !kept.w.accepted; i++) await kept.page.waitForTimeout(100);
    assert.deepEqual(kept.w.accepted, { parts: 4, bytes: cloudBytes([0, 1, 2, 3]) }, `part 1 is on the device, so it is sent again, got ${JSON.stringify(kept.w.seals)}`);
    assert.ok(kept.w.seals.every((x) => !x.lost), 'a part the device still holds is never declared');
    for (let i = 0; i < 100 && await storedJob(kept.page); i++) await kept.page.waitForTimeout(100);
    assert.equal(await storedJob(kept.page), null, 'the recording finishes and leaves the outbox');
    assert.deepEqual(kept.errors, [], 'no page errors');
    await kept.context.close();

    console.log('PASS cloud-seal-after-kill: a seal after a hard kill takes the cloud count; a part in no copy is declared, a part on the device is sent again');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });

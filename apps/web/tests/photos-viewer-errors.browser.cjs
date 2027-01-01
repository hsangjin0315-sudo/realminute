const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const SID = 'example-photo-viewer';
const OTHER_SID = 'example-other-photos';
const PHOTOS = ['a.jpg', 'b.jpg', 'c.jpg'];
const DELETE_CAUSE = 'Synthetic deletion denied A';
const RECOVERY_CAUSE = 'Synthetic list unavailable B';

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function rejection(cause) {
  return { status: 409, json: { ok: false, error: cause } };
}

function success(photos) {
  return { json: { ok: true, photos } };
}

async function paint(page) {
  await page.evaluate(() => new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  }));
}

async function fixture(browser, server, base, entryUrl, initialPhotos = PHOTOS) {
  const context = await browser.newContext({ viewport: { width: 1000, height: 800 } });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  const deletes = [];
  const reads = [];
  const gates = [];
  const requests = [];
  const lists = new Map([[SID, [...initialPhotos]], [OTHER_SID, ['a.jpg']]]);
  page.on('pageerror', (error) => errors.push(error.message));

  function hold(queue) {
    const arrival = deferred();
    const response = deferred();
    const done = deferred();
    const gate = { arrival, response, done, started: false, request: null };
    queue.push(gate);
    gates.push(gate);
    return gate;
  }

  async function fulfill(route, queue, sid) {
    const gate = queue.shift();
    assert.ok(gate, 'every deletion and held recovery has a planned response');
    gate.started = true;
    gate.request = route.request();
    gate.arrival.resolve();
    try {
      const response = await gate.response.promise;
      if (response.json.ok && response.json.photos) lists.set(sid, response.json.photos);
      await route.fulfill(response);
    } finally {
      gate.done.resolve();
    }
  }

  async function respond(route) {
    const request = route.request();
    const url = new URL(request.url());
    requests.push({ path: url.pathname, sid: url.searchParams.get('session_id') });
    if (url.pathname === '/api/meetings/photo/delete') {
      assert.equal(request.method(), 'POST');
      return fulfill(route, deletes, request.postDataJSON().session_id);
    }
    if (url.pathname === '/api/meetings/photos') {
      const sid = url.searchParams.get('session_id');
      if (reads.length) return fulfill(route, reads, sid);
      return route.fulfill(success(lists.get(sid) ?? []));
    }
    if (url.pathname === '/api/meetings/photo') return route.fulfill({
      contentType: 'image/svg+xml',
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="silver"/></svg>',
    });
    if (url.pathname === '/api/meetings/attachments') return route.fulfill({ json: { ok: true, attachments: [] } });
    if (url.pathname === '/api/meetings/hwpx/status') return route.fulfill({ json: { ok: true, renders: [] } });
    throw new Error(`Unexpected synthetic API request: ${url.pathname}`);
  }

  await page.route('**/api/meetings/**', async (route) => {
    try { await respond(route); }
    catch (error) {
      errors.push(error.message);
      await route.abort();
    }
  });
  await page.route(`${base}/photos-viewer-errors`, async (route) => route.fulfill({
    contentType: 'text/html',
    body: await server.transformIndexHtml('/photos-viewer-errors', `<html><body><main id="app"></main><script type="module" src="${entryUrl}"></script></body></html>`),
  }));

  async function show(sid) {
    const loaded = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return url.pathname === '/api/meetings/photos' && url.searchParams.get('session_id') === sid;
    });
    await page.evaluate((next) => { window.show(next); window.renderMaterials(); }, sid);
    await (await loaded).finished();
    await paint(page);
    await page.getByRole('button', { name: '사진 1 크게 보기', exact: true }).waitFor();
  }

  async function reply(gate, response) {
    await gate.arrival.promise;
    const received = page.waitForResponse((result) => result.request() === gate.request);
    gate.response.resolve(response);
    await (await received).finished();
    await paint(page);
  }

  const dialog = page.getByRole('dialog');
  const deleteStatus = dialog.getByRole('status').filter({ hasText: /^사진을 지우지 못했습니다/ });
  async function open(index = 0) {
    await page.getByRole('button', { name: `사진 ${index + 1} 크게 보기`, exact: true }).click();
    await dialog.waitFor();
  }

  async function confirmDelete(name) {
    const gate = deletes[0];
    assert.ok(gate);
    await dialog.getByRole('button', { name: '사진 지우기', exact: true }).click();
    assert.equal(gate.started, false);
    await dialog.getByRole('button', { name: '사진 지우기 확인', exact: true }).click();
    await gate.arrival.promise;
    assert.deepEqual(gate.request.postDataJSON(), { session_id: SID, photo: name });
  }

  async function assertPhoto(name) {
    const surface = await dialog.elementHandle();
    await page.waitForFunction(({ surface, expected }) => {
      return [...surface.querySelectorAll('img')].some((image) =>
        !image.closest('[aria-hidden="true"], [inert]') && new URL(image.src).searchParams.get('photo') === expected);
    }, { surface, expected: name }).catch(async (error) => {
      const appeared = await dialog.locator('img').evaluateAll((images) => images.map((image) => ({
        photo: new URL(image.src).searchParams.get('photo'),
        alt: image.alt,
        hidden: !!image.closest('[aria-hidden="true"], [inert]'),
      })));
      throw new Error(`Expected photo ${name}, rendered ${JSON.stringify(appeared)}`, { cause: error });
    });
  }

  async function close() {
    for (const gate of gates) gate.response.resolve(rejection('Synthetic fixture cleanup'));
    await Promise.all(gates.filter((gate) => gate.started).map((gate) => gate.done.promise));
    await context.close();
  }

  try {
    await page.goto(`${base}/photos-viewer-errors`);
    await show(SID);
  } catch (error) {
    await close();
    throw error;
  }
  return {
    page, dialog, deleteStatus, errors, requests, show, open, reply, assertPhoto, close, confirmDelete,
    holdDelete: () => hold(deletes),
    holdRead: () => hold(reads),
  };
}

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'photos-viewer-errors-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    fs.writeFileSync(entry, `import React from 'react';
import { createRoot } from 'react-dom/client';
import { Materials } from '../../src/features/workspace/Materials.tsx';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import '../../src/app.css';
const root = createRoot(document.getElementById('app'));
Object.assign(window, {
  show: (sid) => wsStore().set({ sid, currentVersion: 1 }),
  renderMaterials: () => root.render(<Materials />),
});`);
    const { createServer } = await import('vite');
    server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

    async function run(name, check, initialPhotos) {
      const f = await fixture(browser, server, base, entryUrl, initialPhotos);
      try {
        await check(f);
        assert.deepEqual(f.errors, []);
        console.log(`PASS photos-viewer-errors: ${name}`);
      } finally { await f.close(); }
    }

    await run('deletion cause survives pending and failed recovery, then rendered retry succeeds', async (f) => {
      await f.open();
      const deletion = f.holdDelete();
      const recovery = f.holdRead();
      await f.confirmDelete('a.jpg');
      await f.reply(deletion, rejection(DELETE_CAUSE));
      await recovery.arrival.promise;
      await f.assertPhoto('a.jpg');
      await f.deleteStatus.filter({ hasText: DELETE_CAUSE }).waitFor();
      assert.equal(await f.dialog.getByRole('button', { name: '다시 시도', exact: true }).isEnabled(), true);
      assert.equal(await f.dialog.getByRole('button', { name: '닫기', exact: true }).isVisible(), true);
      assert.equal(await f.dialog.getByRole('button', { name: '사진 지우기', exact: true }).count(), 1);
      await f.reply(recovery, rejection(RECOVERY_CAUSE));
      await f.page.locator('[data-materials]').getByRole('alert', { includeHidden: true }).filter({ hasText: RECOVERY_CAUSE }).waitFor();
      await f.assertPhoto('a.jpg');
      assert.ok((await f.deleteStatus.innerText()).includes(DELETE_CAUSE));
      assert.equal(await f.dialog.getByText(RECOVERY_CAUSE, { exact: false }).count(), 0);
      const retry = f.holdDelete();
      await f.dialog.getByRole('button', { name: '다시 시도', exact: true }).click();
      await retry.arrival.promise;
      assert.equal(retry.request.postDataJSON().photo, 'a.jpg');
      assert.equal(await f.deleteStatus.count(), 0);
      assert.equal(await f.dialog.getByRole('button', { name: '사진 지우기', exact: true }).isDisabled(), true);
      await f.reply(retry, success(['b.jpg', 'c.jpg']));
      await f.assertPhoto('b.jpg');
      assert.equal(await f.deleteStatus.count(), 0);
      assert.equal(f.requests.filter((request) => request.path.endsWith('/photos')).length, 2);
    });

    for (const action of ['dismiss', 'navigate']) {
      await run(`${action} discards an existing explanation even when returning to the same photo`, async (f) => {
        await f.open();
        const deletion = f.holdDelete();
        const recovery = f.holdRead();
        await f.confirmDelete('a.jpg');
        await f.reply(deletion, rejection(DELETE_CAUSE));
        await f.reply(recovery, success(PHOTOS));
        await f.deleteStatus.filter({ hasText: DELETE_CAUSE }).waitFor();
        if (action === 'dismiss') {
          await f.dialog.getByRole('button', { name: '닫기', exact: true }).click();
          await f.dialog.waitFor({ state: 'hidden' });
          await f.open();
        } else {
          await f.dialog.getByRole('button', { name: '다음', exact: true }).first().click();
          await f.assertPhoto('b.jpg');
          assert.equal(await f.deleteStatus.count(), 0);
          await f.dialog.getByRole('button', { name: '이전', exact: true }).first().click();
        }
        await f.assertPhoto('a.jpg');
        assert.equal(await f.deleteStatus.count(), 0);
      });
    }

    for (const action of ['dismiss', 'navigate', 'navigate-return']) {
      await run(`a pending failure cannot restore an explanation after ${action}`, async (f) => {
        await f.open();
        const deletion = f.holdDelete();
        const recovery = f.holdRead();
        await f.confirmDelete('a.jpg');
        await deletion.arrival.promise;
        if (action === 'dismiss') {
          await f.dialog.getByRole('button', { name: '닫기', exact: true }).click();
          await f.dialog.waitFor({ state: 'hidden' });
          await f.open();
        } else {
          await f.dialog.getByRole('button', { name: '다음', exact: true }).first().click();
          await f.assertPhoto('b.jpg');
          if (action === 'navigate-return') {
            await f.dialog.getByRole('button', { name: '이전', exact: true }).first().click();
            await f.assertPhoto('a.jpg');
          }
        }
        await f.reply(deletion, rejection(DELETE_CAUSE));
        await f.reply(recovery, success(PHOTOS));
        await f.page.locator('[data-materials]').getByRole('status', { includeHidden: true }).filter({ hasText: DELETE_CAUSE }).waitFor();
        assert.equal(await f.deleteStatus.count(), 0);
        if (action === 'navigate') {
          await f.dialog.getByRole('button', { name: '이전', exact: true }).first().click();
          await f.assertPhoto('a.jpg');
          assert.equal(await f.deleteStatus.count(), 0);
        }
      });
    }

    await run('a delayed success keeps a dismissed viewer closed', async (f) => {
      await f.open();
      const deletion = f.holdDelete();
      await f.confirmDelete('a.jpg');
      await deletion.arrival.promise;
      await f.dialog.getByRole('button', { name: '닫기', exact: true }).click();
      await f.dialog.waitFor({ state: 'hidden' });
      await f.reply(deletion, success(['b.jpg', 'c.jpg']));
      assert.equal(await f.dialog.count(), 0);
      await f.open();
      await f.assertPhoto('b.jpg');
      assert.equal(await f.deleteStatus.count(), 0);
    });

    await run('a delayed success settles from the photo reached by navigation', async (f) => {
      await f.open(2);
      const deletion = f.holdDelete();
      await f.confirmDelete('c.jpg');
      await deletion.arrival.promise;
      assert.equal(await f.dialog.getByRole('button', { name: '다음', exact: true }).isDisabled(), true);
      const previous = f.dialog.getByRole('button', { name: '이전', exact: true });
      await previous.click();
      await f.assertPhoto('b.jpg');
      await previous.click();
      await f.assertPhoto('a.jpg');
      await f.reply(deletion, success(['a.jpg', 'b.jpg']));
      await f.assertPhoto('a.jpg');
      assert.equal(await f.deleteStatus.count(), 0);
    });

    for (const returned of [false, true]) {
      await run(`a pending failure stays with its meeting${returned ? ' even after returning' : ''}`, async (f) => {
        await f.open();
        const deletion = f.holdDelete();
        await f.confirmDelete('a.jpg');
        await deletion.arrival.promise;
        await f.show(OTHER_SID);
        await f.dialog.waitFor({ state: 'hidden' });
        if (returned) await f.show(SID);
        await f.open();
        const readCount = f.requests.filter((request) => request.path.endsWith('/photos')).length;
        await f.reply(deletion, rejection(DELETE_CAUSE));
        await f.assertPhoto('a.jpg');
        assert.equal(await f.deleteStatus.count(), 0);
        assert.equal(await f.page.locator('[data-materials] > p[role="status"]').count(), 0);
        assert.equal(f.requests.filter((request) => request.path.endsWith('/photos')).length, readCount);
        assert.equal(await f.dialog.getByRole('button', { name: '사진 지우기', exact: true }).isEnabled(), true);
      });
    }

    await run('retrying the last photo closes only after successful deletion', async (f) => {
      await f.open();
      const deletion = f.holdDelete();
      const recovery = f.holdRead();
      await f.confirmDelete('only.jpg');
      await f.reply(deletion, rejection(DELETE_CAUSE));
      await f.reply(recovery, rejection(RECOVERY_CAUSE));
      await f.assertPhoto('only.jpg');
      const retry = f.holdDelete();
      await f.dialog.getByRole('button', { name: '다시 시도', exact: true }).click();
      await retry.arrival.promise;
      await f.reply(retry, success([]));
      await f.dialog.waitFor({ state: 'hidden' });
      assert.equal(await f.page.getByRole('button', { name: '사진 1 크게 보기', exact: true }).count(), 0);
    }, ['only.jpg']);
  } finally {
    if (browser) await browser.close();
    if (server) await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exit(1); });

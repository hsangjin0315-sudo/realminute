const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { chromium } = require('playwright');
const Y = require('yjs');

async function restoreConfirmation(page) {
  const dialog = page.getByRole('dialog', { name: '저장된 판본 v1으로 되돌릴까요?', exact: true });
  await dialog.waitFor();
  return dialog;
}

(async () => {
  const root = path.resolve(__dirname, '..');
  const repo = path.resolve(root, '../..');
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'demo-restore672-'));
  const entry = path.join(root, '.rmh', 'shared-restore-entry.tsx');
  let host, vite, browser, sid, backend, directory;
  const errors = [];
  async function startBackend() {
    host = spawn('python3', [path.join(repo, 'server/tests/shared_restore672_host.py'), '--root', temporary,
      ...(sid ? ['--sid', sid] : [])], {
      env: { ...process.env, PYTHONPATH: `${repo}/server/src:${repo}/server/tests` }, stdio: ['ignore', 'pipe', 'pipe'],
    });
    host.stderr.on('data', bytes => process.stderr.write(bytes));
    const ready = await Promise.race([
      once(host.stdout, 'data').then(([bytes]) => JSON.parse(bytes.toString().split('\n')[0])),
      once(host, 'exit').then(([code]) => { throw new Error(`Synthetic backend exited ${code}`); }),
    ]);
    sid = ready.sid;
    directory = ready.directory;
    backend = `http://127.0.0.1:${ready.port}`;
  }
  async function stopBackend() {
    if (host && host.exitCode === null) {
      const stopped = once(host, 'exit');
      host.kill('SIGTERM');
      await stopped;
    }
  }
  async function serverWithUi() {
    const { createServer } = await import('vite');
    vite = await createServer({ root, server: { host: '127.0.0.1', port: 0,
      proxy: { '/api': { target: backend, ws: true } } } });
    await vite.listen();
    return `http://127.0.0.1:${vite.httpServer.address().port}`;
  }
  async function view(base) {
    const context = await browser.newContext({ permissions: ['local-network-access'] });
    const page = await context.newPage();
    page.on('pageerror', error => errors.push(error.message));
    await page.route(`${base}/restore-check`, async route => route.fulfill({ contentType: 'text/html', body:
      await vite.transformIndexHtml('/restore-check', '<html><body><div id="app"></div><script type="module" src="/.rmh/shared-restore-entry.tsx"></script></body></html>') }));
    await page.goto(`${base}/restore-check`);
    await page.waitForFunction(() => window.openEditor && window.liveStore.get().link === 'up');
    await page.evaluate(() => window.openEditor());
    try {
      await page.waitForFunction(() => window.editStore().get().shared && !window.editStore().get().busy && window.__editTest.admission().room);
    } catch (error) {
      process.stderr.write(JSON.stringify(await page.evaluate(() => ({ edit: window.editStore().get(), live: window.liveStore.get(), admission: window.__editTest.admission() }))) + '\n');
      throw error;
    }
    return page;
  }
  async function rawPeer(text) {
    const socket = new WebSocket(backend.replace('http:', 'ws:') + '/api/meetings/ws');
    const doc = new Y.Doc();
    await new Promise((resolve, reject) => {
      socket.onerror = reject;
      socket.onmessage = event => {
        const message = JSON.parse(event.data);
        if (message.t === 'hello') socket.send(JSON.stringify({ t: 'edit.join', sid, join: 'demo-raw-peer' }));
        if (message.t === 'edit.state') {
          for (const u of message.updates) Y.applyUpdate(doc, Buffer.from(u, 'base64'));
          const body = doc.getText('minutes');
          doc.transact(() => { body.delete(0, body.length); body.insert(0, text); });
          socket.send(JSON.stringify({ t: 'edit.update', sid, join: message.join, room: message.room,
            u: Buffer.from(Y.encodeStateAsUpdate(doc)).toString('base64') }));
        }
        if (message.t === 'edit.ack') resolve();
      };
    });
    socket.close();
    doc.destroy();
  }
  try {
    await startBackend();
    const saved = (await (await fetch(`${backend}/api/meetings/minutes?session_id=${sid}&version=current`)).json()).minutes;
    const indexBefore = fs.readFileSync(path.join(directory, 'minutes/index.json'));
    fs.mkdirSync(path.dirname(entry), { recursive: true });
    fs.writeFileSync(entry, `import React from 'react';
import { createRoot } from 'react-dom/client';
import { DocPane } from '../src/features/workspace/DocPane.tsx';
import { editOp, editStore, __editTest } from '../src/features/workspace/edit-store.ts';
import { wsStore } from '../src/features/workspace/workspace-store.ts';
import { liveStore, startLive } from '../src/lib/live.ts';
import { ConfirmHost } from '../src/ui/confirm.tsx';
import '../src/app.css';
wsStore().set({ sid: ${JSON.stringify(sid)}, currentVersion: 1, currentMinutesRaw: ${JSON.stringify(saved)}, docRaw: ${JSON.stringify(saved)}, docHtml: '<p>Demo saved minutes</p>' });
Object.assign(window, { editOp, editStore, __editTest, liveStore, openEditor: () => editOp().start() });
startLive();
createRoot(document.getElementById('app')).render(<><DocPane /><ConfirmHost /></>);`);
    let base = await serverWithUi();
    browser = await chromium.launch({ headless: true });
    const first = await view(base), second = await view(base);
    let raw = ' \n\nDemo headingless 🧪\n  trailing whitespace  \n';
    await rawPeer(raw);
    for (const page of [first, second]) await page.waitForFunction(raw => window.__editTest.text() === raw, raw);
    const requests = [];
    first.on('request', request => { if (request.url().endsWith('/restore-shared')) requests.push(request); });
    await first.evaluate(async () => {
      window.editOp().setInfo({ venue: 'Demo quota-only venue' });
      const write = Storage.prototype.setItem;
      Storage.prototype.setItem = () => { throw new Error('Demo quota failure'); };
      try { await window.editOp().restoreSaved(); } finally { Storage.prototype.setItem = write; }
    });
    assert.equal(requests.length, 0);
    assert.match(await first.evaluate(() => window.editStore().get().msg), /보관하지 못해/);
    await first.evaluate(() => window.editOp().setInfo({ venue: 'Demo after quota venue' }));
    raw += 'Demo edit during confirmation\n';
    await first.getByRole('button', { name: '저장된 v1으로 되돌리기', exact: true }).click();
    const duringConfirmation = await restoreConfirmation(first);
    await rawPeer(raw);
    await duringConfirmation.getByRole('button', { name: '되돌리기', exact: true }).click();
    await first.waitForFunction(() => window.editStore().get().msg.includes('그 사이 공유 본문이나 저장 판본이 바뀌었습니다'));
    assert.equal(fs.readdirSync(path.join(directory, 'collab')).filter(name => /^edit-.*\.jsonl$/.test(name)).length, 0);
    for (const page of [first, second]) await page.waitForFunction(raw => window.__editTest.text() === raw, raw);
    await second.evaluate(() => window.editOp().setInfo({ venue: 'Demo retained peer venue' }));
    const old = await first.evaluate(() => window.__editTest.admission());
    await first.getByRole('button', { name: '저장된 v1으로 되돌리기', exact: true }).click();
    const confirmDialog = await restoreConfirmation(first);
    const confirmation = await confirmDialog.innerText();
    await confirmDialog.getByRole('button', { name: '되돌리기', exact: true }).click();
    for (const page of [first, second]) await page.waitForFunction(saved => window.__editTest.text() === saved && !window.editStore().get().busy, saved);
    assert.match(confirmation, /판본 v1/);
    assert.match(confirmation, /모든 편집자/);
    assert.match(confirmation, /먼저 보관/);
    assert.ok(await second.evaluate(() => Object.keys(localStorage).some(key => key.endsWith(':info') && localStorage.getItem(key).includes('Demo retained peer venue'))));
    await first.evaluate(({ old, sid }) => {
      for (const t of ['edit.saved', 'edit.state', 'edit.update', 'edit.ack', 'edit.compact', 'edit.reset'])
        window.__editTest.handle({ t, sid, ...old, version: 99, base: 99, updates: [], seed: true, seq: 999, n: 999 });
    }, { old, sid });
    assert.equal(await first.evaluate(() => window.__editTest.text()), saved);
    assert.deepEqual(fs.readFileSync(path.join(directory, 'minutes/index.json')), indexBefore);
    const archives = fs.readdirSync(path.join(directory, 'collab')).filter(name => /^edit-.*\.jsonl$/.test(name));
    assert.equal(archives.length, 1);
    const archivePath = path.join(directory, 'collab', archives[0]);
    const archiveBefore = fs.readFileSync(archivePath);
    const recovered = new Y.Doc();
    for (const line of archiveBefore.toString().trim().split('\n').slice(1)) Y.applyUpdate(recovered, Buffer.from(JSON.parse(line).u, 'base64'));
    assert.equal(recovered.getText('minutes').toString(), raw);
    recovered.destroy();
    await browser.close();
    browser = null;
    await vite.close();
    vite = null;
    await stopBackend();
    await startBackend();
    base = await serverWithUi();
    browser = await chromium.launch({ headless: true });
    const fresh = await view(base);
    await fresh.waitForFunction(raw => Object.keys(localStorage).some(key => key.endsWith(':raw') && localStorage.getItem(key) === raw), raw);
    const key = await fresh.evaluate(raw => Object.keys(localStorage).find(key => key.endsWith(':raw') && localStorage.getItem(key) === raw).slice(0, -4), raw);
    const draftIndex = await fresh.evaluate(key => window.editStore().get().sharedDrafts.findIndex(draft => draft.key === key), key);
    await fresh.getByRole('button', { name: `보관한 v1 초안 ${draftIndex + 1} 검토`, exact: true }).click();
    assert.equal(await fresh.getByTestId('archive-raw').textContent(), raw);
    assert.equal(await fresh.evaluate(() => window.editStore().get().shared), false);
    assert.equal(await fresh.getByRole('button', { name: '저장', exact: true }).isDisabled(), true);
    await fresh.getByRole('button', { name: '현재 회의 정보를 붙여 개인 편집에 적용', exact: true }).click();
    assert.equal(await fresh.getByTestId('archive-raw').textContent(), raw);
    assert.deepEqual(fs.readFileSync(archivePath), archiveBefore);
    const untouched = await view(base);
    assert.equal(await untouched.evaluate(() => window.__editTest.text()), saved);
    assert.deepEqual(errors, []);
    process.stdout.write('PASS real HTTP/backend/storage + two real views: confirmed current-v1 restore, convergence, retained peer info, stale callbacks, immutable exact raw recovery and fresh-process restart\n');
  } finally {
    if (browser) await browser.close();
    if (vite) await vite.close();
    await stopBackend();
    fs.rmSync(entry, { force: true });
    fs.rmSync(temporary, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

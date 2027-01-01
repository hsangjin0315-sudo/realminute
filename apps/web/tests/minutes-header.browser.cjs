const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const Y = require('yjs');

const saved = '# Demo meeting\n-Demo project\n\n2026-10-24. Demo issuer;\n\n## 회의 개요\n- 목적: Demo purpose\n- 일시: 2026-10-24 14:00~15:00\n- 장소: Demo room\n- 참석자:\n  - Demo group: Demo editor\n\n## 결정\nDemo saved body\n';
const finalBody = '## 회의 개요\n- 목적: Demo rewritten purpose\n\n## 결정\nDemo rewritten body\n';

(async () => {
  const root = path.resolve(__dirname, '..');
  const entry = path.join(root, '.rmh', 'minutes-header-entry.tsx');
  fs.mkdirSync(path.dirname(entry), { recursive: true });
  fs.writeFileSync(entry, `import React from 'react';
import { createRoot } from 'react-dom/client';
import { DocPane } from '../src/features/workspace/DocPane.tsx';
import { editOp, editStore, __editTest } from '../src/features/workspace/edit-store.ts';
import { wsStore } from '../src/features/workspace/workspace-store.ts';
import { liveStore, startLive } from '../src/lib/live.ts';
import { pastStore } from '../src/features/past/past-store.ts';
import '../src/app.css';
const saved = ${JSON.stringify(saved)};
pastStore.set({ selected: { session_id: 'demo-header', title: 'Demo header meeting', status: 'completed', minutes_current_version: 1 }, viewSid: 'demo-header' });
wsStore().set({ sid: 'demo-header', currentVersion: 1, currentMinutesRaw: saved, docRaw: saved, docHtml: '<p>Demo saved body</p>' });
Object.assign(window, { editOp, editStore, __editTest });
startLive();
window.openEditor = async () => {
  if (liveStore.get().link !== 'up') throw new Error('Synthetic live connection not ready');
  await editOp().start();
};
createRoot(document.getElementById('app')).render(<DocPane />);`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  const room = new Y.Doc();
  const peers = new Map();
  const errors = [];
  const messages = [];
  const saves = [];
  let sequence = 0;
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true });
    async function view() {
      const context = await browser.newContext();
      const page = await context.newPage();
      page.on('pageerror', e => errors.push(e.message));
      await page.routeWebSocket('**/api/meetings/ws', socket => {
        socket.onMessage(raw => {
          const msg = JSON.parse(String(raw));
          messages.push(msg);
          const common = { sid: 'demo-header', room: 'demo-room', join: msg.join };
          if (msg.t === 'edit.join') {
            peers.set(socket, msg.join);
            socket.send(JSON.stringify({ ...common, t: 'edit.state', base: 1, seed: sequence === 0,
              seq: sequence, updates: sequence ? [Buffer.from(Y.encodeStateAsUpdate(room)).toString('base64')] : [] }));
          } else if (msg.t === 'edit.update') {
            Y.applyUpdate(room, Buffer.from(msg.u, 'base64'));
            sequence++;
            socket.send(JSON.stringify({ ...common, t: 'edit.ack', seq: sequence }));
            for (const [peer, join] of peers) {
              if (peer !== socket) peer.send(JSON.stringify({ ...common, join, t: 'edit.update', seq: sequence, u: msg.u }));
            }
          } else if (msg.t === 'edit.leave') peers.delete(socket);
          else if (msg.t !== 'edit.snapshot') throw new Error(`Unexpected shared mutation: ${msg.t}`);
        });
      });
      await page.route('**/api/meetings/**', route => {
        const url = new URL(route.request().url());
        if (url.pathname.endsWith('/minutes/preview')) return route.fulfill({ json: { ok: true, html: '<p>Demo preview</p>', errors: [] } });
        if (url.pathname.endsWith('/minutes/edit')) {
          saves.push(route.request().postDataJSON());
          return route.fulfill({ json: { ok: true, unchanged: true, version: 1, base_version: 1, hwpx: [] } });
        }
        if (url.pathname.endsWith('/minutes')) return route.fulfill({ json: { ok: true, version: 1, minutes: saved } });
        return route.fulfill({ json: { ok: true } });
      });
      await page.route(`${base}/header-check`, async route => route.fulfill({ contentType: 'text/html', body:
        await server.transformIndexHtml('/header-check', '<html><body><div id="app"></div><script type="module" src="/.rmh/minutes-header-entry.tsx"></script></body></html>') }));
      await page.goto(`${base}/header-check`);
      await page.waitForFunction(() => window.openEditor);
      await page.evaluate(() => window.openEditor());
      await page.waitForFunction(() => window.editStore().get().shared && !window.editStore().get().busy);
      return page;
    }
    const first = await view();
    const second = await view();
    const source = page => page.locator('#mtg-edit-source-past');
    async function expectBody(page, body) {
      try {
        await page.waitForFunction(body => document.getElementById('mtg-edit-source-past')?.value === body, body, { timeout: 5000 });
      } catch {
        assert.equal(await source(page).inputValue(), body);
      }
      assert.equal(await source(page).inputValue(), body);
    }
    for (const body of ['', 'x', 'xy', '##', '## ', '## 개요\n## 결정\nDemo short body', 'Demo plain again', finalBody]) {
      await source(first).fill(body);
      await expectBody(first, body);
      await expectBody(second, body);
      const canonical = await first.evaluate(() => window.editStore().get().text);
      for (const label of ['- 일시:', '- 장소:', '- 참석자:']) {
        assert.equal(canonical.split(label).length - 1, /^##\s/m.test(body) ? 1 : 0);
      }
      assert.equal(await first.evaluate(() => window.__editTest.text()), await second.evaluate(() => window.__editTest.text()));
    }
    await source(second).press('End');
    await source(second).pressSequentially(' Demo peer');
    const peerBody = await source(second).inputValue();
    await expectBody(first, peerBody);
    await first.evaluate(() => window.editOp().setInfo({ venue: 'Demo local info change' }));
    await first.getByRole('button', { name: '닫기 · 고친 본문은 남음', exact: true }).click();
    await first.locator('section[data-notice]').getByRole('status').getByText('공유 편집을 닫았습니다. 고친 본문은 공유 문서에 남아 있으며, 다시 편집하면 이어서 볼 수 있습니다. 회의 정보 수정은 이 창의 보관 초안에서 따로 검토하세요', { exact: true }).waitFor();
    assert.ok(await first.evaluate(() => Object.keys(localStorage).some(key => key.endsWith(':info') && localStorage.getItem(key).includes('Demo local info change'))));
    await first.getByText('Demo saved body', { exact: true }).waitFor();
    await expectBody(second, peerBody);
    const third = await view();
    await expectBody(third, peerBody);
    const restored = await third.evaluate(() => window.editStore().get().text);
    for (const label of ['- 일시:', '- 장소:', '- 참석자:']) assert.equal(restored.split(label).length - 1, 1);
    await third.getByRole('button', { name: '저장', exact: true }).click();
    await third.waitForFunction(() => !window.editStore().get().open);
    assert.equal(saves.length, 1);
    assert.equal(saves[0].minutes, restored);
    assert.equal(saves[0].shared_edit, true);
    assert.ok(messages.every(msg => ['edit.join', 'edit.update', 'edit.ack', 'edit.snapshot', 'edit.leave'].includes(msg.t)));
    assert.deepEqual(errors, []);
    console.log('PASS: two shared views preserve cleared/retyped bodies and heading transitions; peer edits, close, fresh-context rejoin and canonical save payload survive without metadata duplication');
  } finally {
    if (browser) await browser.close();
    room.destroy();
    await server.close();
    fs.rmSync(entry, { force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

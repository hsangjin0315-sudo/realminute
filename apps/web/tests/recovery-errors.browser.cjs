const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-errors-'));
  const entry = path.join(owned, 'entry.tsx');
  const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
  fs.writeFileSync(entry, `import React from 'react';
import { createRoot } from 'react-dom/client';
import { RowUndo } from '../../src/features/note/NoteInfo.tsx';
import { pastStore } from '../../src/features/past/past-store.ts';
import { ReviewChanges } from '../../src/features/workspace/ReviewChanges.tsx';
import { Materials } from '../../src/features/workspace/Materials.tsx';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import { startLive } from '../../src/lib/live.ts';
import '../../src/app.css';
const root = createRoot(document.getElementById('app'));
const change = { id: 'synthetic-change', field: 'venue', before: 'A', after: 'B', by: 'ai', version: 1, state: 'applied' };
pastStore.set({ selected: { session_id: 'synthetic-meeting', info_changes: [change] } });
wsStore().set({ sid: 'synthetic-meeting' });
Object.assign(window, {
  startLive,
  renderUndo: () => root.render(<RowUndo row="venue" />),
  renderReview: () => root.render(<ReviewChanges sid="synthetic-meeting" version={3} record={{ trace: { review: { of_version: 2 } } }} />),
  renderMaterials: () => root.render(<Materials />),
});`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({ viewport: { width: 320, height: 800 } });
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    let live;
    await page.routeWebSocket('**/api/meetings/ws', socket => { live = socket; });
    let undoCalls = 0, reviewCalls = 0, listCalls = 0;
    let list = ['original.jpg'], listFails = true, uploadResult, deleteResult;
    let pendingUpload, pendingDelete;
    const cause = '합성 검토 자료를 읽지 못했습니다. 임시 저장소가 잠겨 있으므로 잠시 뒤 다시 불러와 주세요. 전체 사유가 좁은 화면에서도 보여야 합니다.';
    await page.route('**/api/**', async route => {
      const url = new URL(route.request().url());
      const json = value => route.fulfill({ json: value });
      const fail = error => route.fulfill({ status: 503, json: { ok: false, error } });
      switch (url.pathname) {
        case '/api/meetings/info/undo': {
          const body = route.request().postDataJSON();
          assert.deepEqual(body, { session_id: 'synthetic-meeting', change_id: 'synthetic-change', direction: undoCalls < 2 ? 'undo' : 'redo' });
          undoCalls++;
          return undoCalls === 1 ? fail('합성 되돌리기 실패') : json({ ok: true });
        }
        case '/api/meetings/session': return json({ ok: true, session: { session_id: 'synthetic-meeting', info_changes: [{ id: 'synthetic-change', field: 'venue', by: 'ai', version: 1, state: undoCalls === 2 ? 'undone' : 'applied' }] } });
        case '/api/meetings/minutes/review-changes':
          reviewCalls++;
          return reviewCalls === 1 ? fail(cause) : json({ ok: true, source: 'reviewer', of_version: 2, changes: [{ type: '사실 정정', section: '', before: '합성 이전 내용', after: '합성 수정 내용', reason: '합성 근거' }] });
        case '/api/meetings/photos':
          listCalls++;
          return listFails ? fail('합성 사진 목록 잠금') : json({ ok: true, photos: list });
        case '/api/meetings/attachments': return json({ ok: true, attachments: [] });
        case '/api/meetings/photo':
          if (route.request().method() === 'GET') return route.fulfill({ status: 204 });
          await new Promise(resolve => { pendingUpload = resolve; });
          pendingUpload = undefined;
          return uploadResult.error ? fail(uploadResult.error) : json({ ok: true, photos: uploadResult.photos });
        case '/api/meetings/photo/delete':
          await new Promise(resolve => { pendingDelete = resolve; });
          pendingDelete = undefined;
          return deleteResult.error ? fail(deleteResult.error) : json({ ok: true, photos: deleteResult.photos });
        default: throw new Error(`Unexpected API request ${url.pathname}`);
      }
    });
    await page.route(`${base}/recovery-errors`, async route => route.fulfill({ contentType: 'text/html', body:
      await server.transformIndexHtml('/recovery-errors', `<html><body><main id="app"></main><script type="module" src="${entryUrl}"></script></body></html>`) }));
    await page.goto(`${base}/recovery-errors`);
    await page.waitForFunction(() => typeof window.renderUndo === 'function');
    await page.evaluate(() => window.renderUndo());
    await page.getByRole('button', { name: '되돌리기', exact: true }).click();
    await page.getByRole('alert').filter({ hasText: '합성 되돌리기 실패' }).waitFor();
    assert.match(await page.getByRole('alert').innerText(), /다시 시도/);
    assert.equal(await page.getByRole('alert').isVisible(), true);
    await page.getByRole('button', { name: '되돌리기', exact: true }).click();
    await page.getByRole('button', { name: '다시 적용', exact: true }).waitFor();
    assert.equal(await page.getByRole('alert').count(), 0);
    await page.getByRole('button', { name: '다시 적용', exact: true }).click();
    await page.getByRole('button', { name: '되돌리기', exact: true }).waitFor();
    assert.equal(undoCalls, 3);
    console.log('PASS: RowUndo displays server failure and retries undo and redo');

    await page.evaluate(() => window.renderReview());
    const alert = page.getByRole('alert');
    await alert.filter({ hasText: cause }).waitFor();
    assert.match(await alert.innerText(), /고친 곳 목록을 불러오지 못했습니다/);
    const geometry = await alert.evaluate((element, cause) => {
      const text = [...element.children].find(child => child.textContent.includes(cause));
      const range = document.createRange();
      range.selectNodeContents(text);
      const outer = element.getBoundingClientRect();
      return { outer: { left: outer.left, right: outer.right, top: outer.top, bottom: outer.bottom }, rects: [...range.getClientRects()].map(r => ({ left: r.left, right: r.right, top: r.top, bottom: r.bottom })), client: text.clientHeight, scroll: text.scrollHeight };
    }, cause);
    assert.ok(geometry.rects.length > 1, 'the long server cause wraps at 320px');
    assert.ok(geometry.scroll <= geometry.client + 1, 'the entire cause fits its text container');
    assert.ok(geometry.rects.every(r => r.left >= 0 && r.right <= 320 && r.top >= geometry.outer.top && r.bottom <= geometry.outer.bottom), 'all cause lines remain inside the visible alert');
    const retry = page.getByRole('button', { name: '다시 불러오기', exact: true });
    const retryBox = await retry.boundingBox();
    assert.ok(retryBox.x >= 0 && retryBox.x + retryBox.width <= 320, 'retry remains on screen');
    await retry.click();
    await page.getByRole('button', { name: '검토가 고친 곳 1군데', exact: true }).click();
    await page.getByRole('dialog').getByText('합성 수정 내용', { exact: true }).waitFor();
    assert.equal(await page.getByRole('alert').count(), 0);
    assert.equal(reviewCalls, 2);
    await page.keyboard.press('Escape');
    console.log('PASS: ReviewChanges preserves full cause and retry at 320px and opens recovered list');

    await page.evaluate(() => { window.renderMaterials(); window.startLive(); });
    await page.locator('[data-materials]').getByRole('alert').filter({ hasText: '합성 사진 목록 잠금' }).waitFor();
    listFails = false;
    await page.getByRole('button', { name: '다시 불러오기', exact: true }).click();
    await page.getByRole('button', { name: '사진 1 크게 보기', exact: true }).waitFor();
    assert.equal(listCalls, 2);
    const waitPending = async getter => {
      const until = Date.now() + 8000;
      while (!getter()) {
        assert.ok(Date.now() < until, 'mock request must arrive');
        await new Promise(resolve => setTimeout(resolve, 10));
      }
    };
    await waitPending(() => live);
    const broadcast = async (v, photos) => {
      live.send(JSON.stringify({ t: 'photos', session_id: 'synthetic-meeting', v, photos }));
      await page.waitForFunction(expected => [...document.querySelectorAll('[data-materials] ul img')].map(img => new URL(img.src).searchParams.get('photo')).join(',') === expected.join(','), photos);
    };
    const upload = async result => {
      uploadResult = result;
      await page.getByLabel('사진 선택', { exact: true }).setInputFiles({ name: 'synthetic.jpg', mimeType: 'image/jpeg', buffer: Buffer.from('synthetic photo payload') });
      await waitPending(() => pendingUpload);
      await page.getByRole('status').filter({ hasText: '올리는 중' }).waitFor();
    };
    const finishUpload = async () => {
      pendingUpload();
      await page.waitForFunction(() => !document.querySelector('[aria-label="사진 추가"]').disabled);
    };
    await upload({ photos: ['response.jpg'] });
    await broadcast(1, ['live.jpg']);
    await finishUpload();
    assert.equal(await page.getByRole('status').count(), 0, 'successful upload clears progress after its live broadcast');
    assert.equal(await page.locator('[data-materials]').getByRole('alert').count(), 0, 'successful upload leaves no list failure');
    assert.match(await page.locator('[data-materials] ul img').getAttribute('src'), /live.jpg/);
    await upload({ error: '합성 사진 업로드 실패' });
    await broadcast(2, ['newer.jpg']);
    const beforeStaleUpload = listCalls;
    await finishUpload();
    await page.getByRole('status').filter({ hasText: 'synthetic.jpg: 합성 사진 업로드 실패' }).waitFor();
    assert.equal(listCalls, beforeStaleUpload, 'a live list must not trigger a competing reload');
    assert.match(await page.locator('[data-materials] ul img').getAttribute('src'), /newer.jpg/);
    await upload({ error: '합성 전체 업로드 실패' });
    list = ['reloaded.jpg'];
    await finishUpload();
    await page.waitForFunction(() => document.querySelector('[data-materials] ul img')?.src.includes('reloaded.jpg'));
    assert.equal(listCalls, beforeStaleUpload + 1, 'all-failed upload reloads its invalidated list');
    console.log('PASS: Materials list failure/retry and upload completion retain live ordering and reload on total failure');

    const remove = async result => {
      deleteResult = result;
      await page.getByRole('button', { name: '사진 1 크게 보기', exact: true }).click();
      await page.getByRole('button', { name: '사진 지우기', exact: true }).click();
      await page.getByRole('button', { name: '사진 지우기 확인', exact: true }).click();
      await waitPending(() => pendingDelete);
    };
    await remove({ error: '합성 사진 삭제 실패' });
    list = ['delete-reloaded.jpg'];
    const beforeDelete = listCalls;
    pendingDelete();
    await page.waitForFunction(() => document.querySelector('[data-materials] ul img')?.src.includes('delete-reloaded.jpg'));
    await page.keyboard.press('Escape');
    await page.getByRole('status').filter({ hasText: '합성 사진 삭제 실패' }).waitFor();
    assert.equal(listCalls, beforeDelete + 1, 'delete failure reloads the invalidated list');
    await remove({ error: '합성 이전 삭제 실패' });
    await broadcast(3, ['latest.jpg']);
    pendingDelete();
    await page.waitForFunction(() => !document.querySelector('[aria-label="사진 추가"]').disabled);
    await page.keyboard.press('Escape');
    await page.getByRole('status').filter({ hasText: '합성 이전 삭제 실패' }).waitFor();
    assert.equal(listCalls, beforeDelete + 1, 'delete failure after live update must not reload');
    assert.match(await page.locator('[data-materials] ul img').getAttribute('src'), /latest.jpg/);
    await remove({ photos: ['obsolete.jpg'] });
    await broadcast(4, []);
    pendingDelete();
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    await page.waitForFunction(() => !document.querySelector('[aria-label="사진 추가"]').disabled);
    assert.equal(await page.locator('[data-materials] ul img').count(), 0, 'late delete response must not restore a photo removed by live');
    assert.equal(await page.getByRole('status').count(), 0);
    assert.equal(await page.locator('[data-materials]').getByRole('alert').count(), 0);
    assert.deepEqual(errors, []);
    console.log('PASS: Materials delete completion reloads only without newer live data and clears errors on success');
  } finally {
    if (browser) await browser.close();
    await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

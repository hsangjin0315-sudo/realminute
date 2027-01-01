// Synthetic component browser checks. Starts and closes its own Vite server on a free port.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-recovery-'));
  const entry = path.join(owned, 'entry.tsx');
  const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
  fs.writeFileSync(entry, `import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Segmented } from '../../src/ui/segmented.tsx';
import { App } from '../../src/App.tsx';
import { liveStore } from '../../src/lib/live.ts';
import { flowStore } from '../../src/features/new/flow-store.ts';
import { reg } from '../../src/registry.ts';
import { CompletionAlerts } from '../../src/features/new/CompletionAlerts.tsx';
import { RecordingJoinDialog } from '../../src/features/new/RecordingJoinDialog.tsx';
import { chooseRecording } from '../../src/lib/recording-join.ts';
import { notifyJobStage } from '../../src/lib/completion-alerts.ts';
import { MissingAttachmentsDialog } from '../../src/features/new/MissingAttachmentsDialog.tsx';
import { ExportPopover } from '../../src/features/workspace/ExportPopover.tsx';
import { postTranscribe } from '../../src/lib/attachment-submission.ts';
import { wsOp, wsStore } from '../../src/features/workspace/workspace-store.ts';
import '../../src/app.css';
wsStore().set({ sid: 'synthetic-meeting', currentVersion: 1 });
Object.assign(window, { postTranscribe, wsOp, wsStore, chooseRecording, notifyJobStage });
function Choices({ label }) {
  const [value, setValue] = useState('first');
  return <Segmented label={label} value={value} onChange={setValue} options={[
    { value: 'first', label: 'First' }, { value: 'hidden', label: 'Hidden', hidden: true },
    { value: 'second', label: 'Second', dot: true }, { value: 'last', label: 'Last' },
  ]} />;
}
const root = createRoot(document.getElementById('app'));
window.renderApp = () => {
  liveStore.set({ sessions: { 'synthetic-peer': { session_id: 'synthetic-peer', status: 'recording', title: 'Synthetic shared meeting' } } });
  root.render(<App />);
};
Object.assign(window, { flowStore, liveStore });
root.render(<><CompletionAlerts /><ExportPopover /><MissingAttachmentsDialog /><RecordingJoinDialog /><Choices label="Synthetic choices" /><Choices label="Independent choices" /></>);`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage();
    await page.addInitScript(() => {
      window.alerts = [];
      window.Notification = class {
        static permission = 'granted';
        static async requestPermission() { return 'granted'; }
        constructor(title) { window.alerts.push(title); }
        close() {}
      };
    });
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    let requests = [], transcript = false;
    await page.route('**/api/meetings/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/transcribe')) {
        const body = route.request().postDataJSON(); requests.push(body);
        if (!body.acknowledged_missing_attachment_ids) return route.fulfill({ status: 409, json: {
          ok: false, block: 'missing-attachments', error: 'Synthetic missing reference',
          missing_attachments: [{ id: 'inputs/attachments/reference.txt', name: 'reference.txt' }],
        } });
        return route.fulfill({ json: { ok: true, job_id: 'synthetic-job' } });
      }
      if (url.pathname.endsWith('/sessions')) return route.fulfill({ json: { ok: true, sessions: [], total: 0 } });
      if (url.pathname.endsWith('/projects')) return route.fulfill({ json: { ok: true, projects: [] } });
      if (url.pathname.endsWith('/profile-options')) return route.fulfill({ json: { ok: true, audiences: [], short_confirm_sec: 60 } });
      if (url.pathname.endsWith('/transcript/segments')) return route.fulfill({ json: {
        ok: true, segments: transcript ? [{ text: 'Synthetic transcript', start_sec: 0, end_sec: 1 }] : [], next_offset: null,
      } });
      return route.fulfill({ json: { ok: true } });
    });
    await page.route(`${base}/recovery`, async route => route.fulfill({ contentType: 'text/html', body:
      await server.transformIndexHtml('/recovery', `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`) }));
    await page.goto(`${base}/recovery`);
    await page.getByRole('button', { name: '내보내기', exact: true }).waitFor();
    await page.getByRole('button', { name: '작업 알림 켜기', exact: true }).click();
    await page.getByRole('button', { name: '작업 알림 끄기', exact: true }).waitFor();
    await page.evaluate(() => { window.notifyJobStage('synthetic-job', 'awaiting_answer', () => {}); window.notifyJobStage('synthetic-job', 'awaiting_answer', () => {}); });
    assert.equal(await page.evaluate(() => window.alerts.length), 1);
    await page.evaluate(() => { window.joinResult = undefined; window.chooseRecording([{ session_id: 'synthetic-peer', title: 'Synthetic peer meeting' }]).then(value => { window.joinResult = value; }); });
    await page.getByRole('button', { name: '메모로 참여', exact: true }).click();
    await page.waitForFunction(() => window.joinResult === 'synthetic-peer');

    const begin = () => page.evaluate(() => {
      window.result = null;
      window.postTranscribe({ session_id: 'synthetic-meeting', attachment_ids: ['inputs/attachments/reference.txt'] })
        .then(value => { window.result = value; }, error => { window.result = { cancelled: error.name, message: error.message }; });
    });
    await begin();
    await page.getByRole('dialog', { name: '참고 파일이 빠져 있습니다' }).waitFor();
    await page.getByText('reference.txt', { exact: true }).waitFor();
    await page.getByRole('button', { name: '돌아가기', exact: true }).click();
    await page.waitForFunction(() => window.result !== null);
    assert.equal(requests.length, 1);
    await begin();
    await page.getByRole('button', { name: '제외하고 강제 진행', exact: true }).click();
    await page.waitForFunction(() => window.result?.job_id === 'synthetic-job');
    assert.deepEqual(requests.at(-1).acknowledged_missing_attachment_ids, ['inputs/attachments/reference.txt']);
    await page.getByRole('button', { name: '내보내기', exact: true }).click();
    await page.getByText('전체 녹취가 없어 내려받을 수 없습니다.', { exact: true }).waitFor();
    assert.equal(await page.getByRole('listitem').filter({ hasText: '녹취 (TXT) · 자막 (SRT)' }).getAttribute('aria-disabled'), 'true');
    assert.equal(await page.getByRole('link', { name: '녹취 (TXT)', exact: true }).count(), 0);
    await page.keyboard.press('Escape');
    transcript = true;
    await page.getByRole('button', { name: '내보내기', exact: true }).click();
    await page.getByRole('link', { name: '녹취 (TXT)', exact: true }).waitFor();
    await page.keyboard.press('Escape');
    const group = page.getByRole('radiogroup', { name: 'Synthetic choices', exact: true });
    const radios = group.getByRole('radio');
    assert.equal(await radios.count(), 3, 'hidden choices are absent');
    assert.equal(await group.locator('[aria-pressed]').count(), 0, 'exclusive choices are not toggle buttons');
    assert.equal(await group.getByRole('img', { name: '새 내용' }).count(), 1);
    await radios.nth(0).focus();
    for (const [key, selected] of [['ArrowRight', 1], ['ArrowDown', 2], ['ArrowRight', 0],
      ['ArrowLeft', 2], ['ArrowUp', 1], ['Home', 0], ['End', 2]]) {
      await page.keyboard.press(key);
      await page.waitForFunction(index => {
        const buttons = document.querySelector('[aria-label="Synthetic choices"]').querySelectorAll('[role="radio"]');
        return buttons[index]?.getAttribute('aria-checked') === 'true' && document.activeElement === buttons[index];
      }, selected);
      assert.deepEqual(await radios.evaluateAll(nodes => nodes.map(node => node.tabIndex)),
        [0, 1, 2].map(index => index === selected ? 0 : -1));
      assert.equal(await group.locator('[aria-checked="true"]').count(), 1);
    }
    const other = page.getByRole('radiogroup', { name: 'Independent choices', exact: true });
    assert.equal(await other.getByRole('radio').nth(0).getAttribute('aria-checked'), 'true');
    await other.getByRole('radio').nth(1).click();
    assert.equal(await other.getByRole('radio').nth(1).getAttribute('aria-checked'), 'true');
    assert.equal(await radios.nth(2).getAttribute('aria-checked'), 'true', 'instances remain independent');
    await page.evaluate(() => window.renderApp());
    await page.getByText('회의를 고르세요', { exact: true }).waitFor();
    assert.equal(await page.evaluate(() => window.flowStore.get().preparedSid), null, 'the landing creates nothing on load');
    await page.getByRole('button', { name: '새 회의', exact: true }).first().click();
    await page.getByText(/이 기기에만 적어 둡니다|아직 회의 목록에 올리지 않은 노트입니다/).waitFor();
    await page.getByRole('textbox', { name: '회의명', exact: true }).fill('Synthetic local draft');
    await page.waitForFunction(() => (localStorage.getItem('ax-meetings-local-note') ?? '').includes('Synthetic local draft'));
    await page.getByRole('button', { name: /녹음 시작/ }).first().waitFor();
    assert.equal(await page.getByRole('dialog', { name: /진행 중인 회의/ }).count(), 0, 'opening the note must not offer to join a peer by itself');
    assert.equal(await page.getByRole('textbox', { name: '회의명', exact: true }).inputValue(), 'Synthetic local draft');
    assert.deepEqual(errors, []);
    console.log('PASS: return, explicit force continue, omission IDs, disabled/enabled transcript downloads, local note on the landing');
  } finally {
    if (browser) await browser.close();
    await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

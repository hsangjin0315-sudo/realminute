const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const MARK = ' · 외부 전송';
const LISTING = { ok: true, default: 'spark', voice: ['gemini'], record: ['gemini'], require_press: true, choices: [
  { id: 'spark', name: 'Spark', sends_to: ['opencode'] }, { id: 'none', name: '이번엔 AI 없이', sends_to: [] },
] };
const finishing = ['up', 'poll', 'down', 'connecting', 'net'].flatMap((link) => ['spark', 'none'].map((model) => ({ link, model })));

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-press-labels-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    fs.writeFileSync(entry, `import { createRoot } from 'react-dom/client';
import { DeviceFinishControl } from '../../src/features/new/RecordingFinishControls.tsx';
import { MissingAttachmentsDialog } from '../../src/features/new/MissingAttachmentsDialog.tsx';
import { RecordingJoinDialog } from '../../src/features/new/RecordingJoinDialog.tsx';
import * as flow from '../../src/features/new/flow.ts';
import { flowStore } from '../../src/features/new/flow-store.ts';
import { liveStore } from '../../src/lib/live.ts';
import { postTranscribe } from '../../src/lib/attachment-submission.ts';
import { chooseRecording } from '../../src/lib/recording-join.ts';
import { optionsStore } from '../../src/features/note/options.ts';
import { setNoteInfo } from '../../src/features/note/note-store.ts';
import { useStore } from '../../src/lib/store.ts';
import { reg } from '../../src/registry.ts';
reg.past = { ...reg.past, openDetail: async () => {} };
Object.assign(window, { flow, flowStore, liveStore, optionsStore, setNoteInfo, postTranscribe, chooseRecording });
function App() {
  const recording = useStore(flowStore, (s) => s.isRecording);
  return <>{recording ? <DeviceFinishControl /> : null}<MissingAttachmentsDialog /><RecordingJoinDialog /></>;
}
createRoot(document.getElementById('app')).render(<App />);`);
    const { createServer } = await import('vite');
    server = await createServer({ root, cacheDir: path.join(owned, 'vite'), server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
    const open = async (respond = () => undefined) => {
      const page = await browser.newPage();
      const stops = [];
      const sent = [];
      const errors = [];
      page.on('pageerror', (error) => errors.push(error.message));
      await page.route('**/*', async (route) => {
        const { pathname } = new URL(route.request().url());
        if (pathname === '/press-labels') return route.fulfill({ contentType: 'text/html', body: await server.transformIndexHtml(pathname,
          `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`) });
        if (!pathname.startsWith('/api/')) return route.continue();
        const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
        if (pathname.endsWith('/stop')) stops.push(route.request().postDataJSON());
        if (pathname.endsWith('/transcribe')) sent.push(route.request().postDataJSON());
        const special = respond(pathname, sent);
        if (special) return json(special, 409);
        if (pathname.endsWith('/authoring-choices')) return json(LISTING);
        if (pathname.endsWith('/transcribe')) return json({ ok: true, job_id: 'demo-job' }, 202);
        if (pathname.endsWith('/job')) return json({ ok: true, job: { stage: 'review_pending', result: { minutes_version: 1 } } });
        return json({ ok: true, session_id: 'demo-1', session: { session_id: 'demo-1', status: 'recording' } });
      });
      await page.goto(`${base}/press-labels`);
      await page.waitForFunction(() => !!window.flow);
      await page.evaluate((listing) => window.optionsStore.set({ authorListing: listing }), LISTING);
      return { page, stops, sent, errors };
    };
    await (await open()).page.close();

    await Promise.all(finishing.map(async ({ link, model }) => {
      const { page, stops, sent, errors } = await open();
      const name = `${link}/${model}`;
      await page.evaluate((state) => { window.liveStore.set({ link: state, sessions: {} }); void window.flow.startRecording(); }, link);
      await page.waitForFunction(() => window.flowStore.get().isRecording);
      await page.evaluate(({ state, model }) => {
        window.liveStore.set({ link: state, sessions: { 'demo-1': { session_id: 'demo-1', status: 'recording' } } });
        window.setNoteInfo({ authorModel: model });
        window.flowStore.set({ elapsedSec: 600, shortConfirmSec: 0 });
      }, { state: link, model });
      await page.waitForTimeout(1500);
      await page.getByRole('button', { name: '마치기', exact: true }).click();
      const confirm = page.getByRole('dialog').getByRole('button', { name: /마치/ });
      const label = (await confirm.textContent()).trim();
      assert.equal(label, link !== 'up' ? '마치기' : `마치고 ${model === 'none' ? '녹취록' : '회의록'} 만들기${MARK}`, name);
      await confirm.click();
      if (link === 'up') {
        for (let i = 0; i < 100 && !sent.length; i++) await page.waitForTimeout(100);
        assert.equal(sent.length, 1, name);
        assert.deepEqual(sent[0].author_choice, { choice: model, sends_to: model === 'none' ? ['gemini'] : ['opencode', 'gemini'] }, name);
      } else {
        await page.waitForFunction(() => window.flowStore.get().stateText.includes('녹음을 저장했습니다. 회의록은 만들지 않았습니다.'));
        assert.deepEqual(sent, [], name);
      }
      assert.deepEqual(stops.map(body => [body.session_id, body.author_choice]), [['demo-1', undefined]], name);
      assert.deepEqual(errors, [], name);
      await page.close();
    }));

    for (const press of [undefined, { choice: 'spark', sends_to: ['opencode'] }]) {
      const { page, sent } = await open((pathname, requests) => pathname.endsWith('/transcribe') && requests.length === 1
        ? { ok: false, block: 'missing-attachments', error: '합성', missing_attachments: [{ id: 'a', name: 'a.txt' }] } : undefined);
      await page.evaluate((author_choice) => { void window.postTranscribe({ session_id: 'demo-1', author_choice }); }, press);
      await page.getByRole('button', { name: `제외하고 강제 진행${press ? MARK : ''}`, exact: true }).click();
      for (let i = 0; i < 50 && sent.length < 2; i++) await page.waitForTimeout(100);
      assert.deepEqual(sent[1].author_choice, press);
      await page.close();
    }

    const { page } = await open();
    await page.evaluate(() => { void window.chooseRecording([{ session_id: 'demo-2', status: 'recording', recording_source: 'portal_recording' }]); });
    for (const label of ['별도 녹음 시작', '함께 녹음']) await page.getByRole('button', { name: `${label}${MARK}`, exact: true }).waitFor();
    console.log('PASS press labels: a button without the mark sends no press, whatever the connection');
  } finally {
    await browser?.close();
    await server?.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

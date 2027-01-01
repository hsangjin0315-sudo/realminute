const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const SID = 'transcript-only-1';
const SEGMENTS = [
  { start_sec: 0, end_sec: 2, text: '합성 녹취 본문' },
  { start_sec: 2, end_sec: 4, text: '두 번째 문장' },
];
const TXT = '합성 녹취 본문\n두 번째 문장';
const SRT = '1\n00:00:00,000 --> 00:00:02,000\n합성 녹취 본문\n\n2\n00:00:02,000 --> 00:00:04,000\n두 번째 문장\n';

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-transcript-only-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    fs.writeFileSync(entry, `import { createRoot } from 'react-dom/client';
import { DetailHeader } from '../../src/features/past/DetailHeader.tsx';
import { pastStore } from '../../src/features/past/past-store.ts';
import { wsOp, wsStore } from '../../src/features/workspace/workspace-store.ts';
Object.assign(window, { __rm: { pastStore, wsOp, wsStore } });
createRoot(document.getElementById('app')).render(<DetailHeader />);`);
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    const { createServer } = await import('vite');
    server = await createServer({
      root,
      cacheDir: path.join(owned, 'vite'),
      server: { host: '127.0.0.1', port: 0 },
    });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true });

    const open = async (transcriptStatus) => {
      const page = await browser.newPage({ acceptDownloads: true });
      const errors = [];
      let segmentReads = 0;
      page.on('pageerror', (error) => errors.push(error.message));
      await page.route('**/*', async (route) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/transcript-only') {
          return route.fulfill({ contentType: 'text/html', body: await server.transformIndexHtml(url.pathname,
            `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`) });
        }
        if (!url.pathname.startsWith('/api/')) return route.continue();
        if (url.pathname === '/api/meetings/transcript/segments') {
          segmentReads += 1;
          return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, session_id: SID, segments: SEGMENTS, count: 2, total: 2, next_offset: null, speaker_names: {} }) });
        }
        if (url.pathname === '/api/meetings/transcript/download') {
          const fmt = url.searchParams.get('format');
          return route.fulfill({
            contentType: fmt === 'srt' ? 'application/x-subrip; charset=utf-8' : 'text/plain; charset=utf-8',
            headers: { 'Content-Disposition': `attachment; filename="transcript.${fmt}"` },
            body: fmt === 'srt' ? SRT : TXT,
          });
        }
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true }) });
      });
      await page.goto(`${base}/transcript-only`);
      await page.waitForFunction(() => !!window.__rm);
      await page.evaluate((status) => {
        const { pastStore, wsOp } = window.__rm;
        pastStore.set({ selected: {
          session_id: status.sid, title: '녹취만 있는 회의', status: 'completed',
          transcribe_status: status.transcribe, meeting_date: '2026-12-28',
        } });
        wsOp().bind(status.sid);
      }, transcriptStatus);
      await page.waitForFunction(() => {
        const s = window.__rm.wsStore().get();
        return s.transcriptTxtHref !== '#' && s.transcript.status !== 'loading';
      });
      await page.evaluate(({ status, segments }) => {
        window.__rm.wsStore().set({
          docHtml: '', docRaw: '',
          transcript: { status: status.transcriptStatus, segments, error: '' },
          currentVersion: null, versionIndex: null,
        });
      }, { status: transcriptStatus, segments: transcriptStatus === 'ready' ? SEGMENTS : [] });
      return { page, errors, segmentReads: () => segmentReads };
    };

    const downloadText = async (page, label, expected, contentType) => {
      const link = page.getByRole('link', { name: label, exact: true });
      const href = await link.getAttribute('href');
      assert.match(href, expected.href, `${label}: href`);
      const response = await page.evaluate(async (url) => {
        const r = await fetch(url);
        return { status: r.status, contentType: r.headers.get('content-type'), body: await r.text() };
      }, href);
      assert.equal(response.status, 200, `${label}: status`);
      assert.match(response.contentType, contentType, `${label}: content type`);
      assert.equal(response.body, expected.body, `${label}: body`);
      const [download] = await Promise.all([page.waitForEvent('download'), link.click()]);
      assert.ok(download.suggestedFilename(), `${label}: filename`);
      await download.cancel().catch(() => {});
    };

    {
      const { page, errors, segmentReads } = await open({ sid: SID, transcribe: 'completed', transcriptStatus: 'ready' });
      const readsBeforeOpen = segmentReads();
      await page.getByRole('button', { name: '내보내기', exact: true }).click();
      const menu = page.getByRole('dialog', { name: '내보내기', exact: true });
      await menu.waitFor();
      assert.equal(segmentReads(), readsBeforeOpen, 'ready transcript is not re-read when the menu opens');
      assert.equal(await menu.getByRole('link', { name: '녹취 (TXT)', exact: true }).isVisible(), true, 'TXT download visible');
      assert.equal(await menu.getByRole('link', { name: '자막 (SRT)', exact: true }).isVisible(), true, 'SRT download visible');
      assert.equal(await menu.getByRole('link', { name: '회의록 (Markdown)', exact: true }).count(), 0, 'no Markdown without a document');
      assert.equal(await menu.getByText('HWPX', { exact: true }).count(), 0, 'no HWPX section without a document');
      assert.equal(await menu.getByRole('button', { name: '다시 확인', exact: true }).count(), 0);
      await downloadText(page, '녹취 (TXT)', { href: /^\/api\/meetings\/transcript\/download\?session_id=transcript-only-1&format=txt$/, body: TXT }, /text\/plain/);
      await downloadText(page, '자막 (SRT)', { href: /^\/api\/meetings\/transcript\/download\?session_id=transcript-only-1&format=srt$/, body: SRT }, /application\/x-subrip/);
      assert.deepEqual(errors, [], 'no page errors');
      await page.close();
    }

    {
      const { page, errors, segmentReads } = await open({ sid: SID, transcribe: 'completed', transcriptStatus: 'loading' });
      await page.getByRole('button', { name: '내보내기', exact: true }).click();
      const menu = page.getByRole('dialog', { name: '내보내기', exact: true });
      await menu.getByRole('link', { name: '녹취 (TXT)', exact: true }).waitFor();
      assert.ok(segmentReads() >= 1, 'loading transcript is fetched when the menu opens');
      await downloadText(page, '녹취 (TXT)', { href: /^\/api\/meetings\/transcript\/download\?session_id=transcript-only-1&format=txt$/, body: TXT }, /text\/plain/);
      assert.deepEqual(errors, [], 'no page errors');
      await page.close();
    }

    {
      const { page } = await open({ sid: 'no-transcript', transcribe: 'processing', transcriptStatus: 'empty' });
      assert.equal(await page.getByRole('button', { name: '내보내기', exact: true }).count(), 0, 'no export button without transcript');
      await page.close();
    }

    console.log('PASS transcript-only meeting: export menu shows and downloads TXT/SRT without a document');
  } finally {
    await browser?.close();
    await server?.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

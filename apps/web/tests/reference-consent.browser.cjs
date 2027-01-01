const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-reference-consent-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    fs.writeFileSync(entry, `import { createRoot } from 'react-dom/client';
import { InfoSettingsPopover } from '../../src/features/note/NoteInfo.tsx';
import { MakeMinutesButton } from '../../src/features/past/MakeMinutesButton.tsx';
import { BodyNotices } from '../../src/features/past/MeetingNotices.tsx';
import { ReferenceConsentHost } from '../../src/ui/ReferenceConsentHost.tsx';
import { loadAuthorChoices, optionsStore } from '../../src/features/note/options.ts';
import { noteStore, setNoteInfo } from '../../src/features/note/note-store.ts';
import { pastStore } from '../../src/features/past/past-store.ts';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import { useStore } from '../../src/lib/store.ts';
import { reg } from '../../src/registry.ts';
reg.flow = { ...reg.flow, adoptJob: () => {}, pollJob: async () => {} };
reg.wsPast = { ...reg.wsPast, sid: () => wsStore().get().sid, reveal: () => {}, onStageChange: () => {} };
Object.assign(window, { loadAuthorChoices, optionsStore, noteStore, setNoteInfo, pastStore, wsStore });
function App() {
  const selected = useStore(pastStore, (s) => s.selected);
  return (
    <div className="p-6 flex flex-col gap-4">
      <InfoSettingsPopover />
      <BodyNotices make={<MakeMinutesButton session={selected} failed={false} />} />
      <MakeMinutesButton session={selected} failed={false} />
      <ReferenceConsentHost />
    </div>
  );
}
createRoot(document.getElementById('app')).render(<App />);`);

    const { createServer } = await import('vite');
    server = await createServer({ root, cacheDir: path.join(owned, 'vite'), server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', (error) => { errors.push(error.message); console.error('PAGEERROR:', error.message); });
    page.on('console', (msg) => { if (msg.type() === 'error') console.error('CONSOLE:', msg.text()); });

    let currentAccount = 'alice';
    const consentByAccount = { alice: {}, bob: {} };
    const transcribeCalls = [];
    const consentCalls = [];
    let currentSession = {
      session_id: 'demo-consent-1',
      title: '합성 확인 회의',
      status: 'completed',
      duration_seconds: 120,
      author_model: 'spark',
      awaiting_reference_consent: false,
    };

    const listingFor = (acct) => ({
      ok: true,
      default: 'spark',
      voice: ['gemini'],
      mcp_writers: ['spark'],
      reference_consent: { ...(consentByAccount[acct] || {}) },
      choices: [
        { id: 'spark', name: 'Spark', sends_to: ['codex', 'opencode'], excerpts: true },
        { id: 'gemini', name: 'Gemini', sends_to: ['gemini'], excerpts: false },
        { id: 'none', name: '이번엔 AI 없이', sends_to: [], excerpts: true },
      ],
    });

    await page.route('**/*', async (route) => {
      const { pathname } = new URL(route.request().url());
      if (pathname === '/reference-consent') {
        return route.fulfill({
          contentType: 'text/html',
          body: await server.transformIndexHtml(
            pathname,
            `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`,
          ),
        });
      }
      if (!pathname.startsWith('/api/')) return route.continue();
      const json = (data, status = 200) => route.fulfill({
        status,
        contentType: 'application/json',
        body: JSON.stringify(data),
      });
      if (pathname === '/api/meetings/authoring-choices') {
        return json(listingFor(currentAccount));
      }
      if (pathname === '/api/meetings/reference-consent') {
        const body = route.request().postDataJSON();
        consentCalls.push({ account: currentAccount, body });
        const store = consentByAccount[currentAccount] || (consentByAccount[currentAccount] = {});
        for (const place of body.places || []) {
          if (body.mode === 'always') store[place] = 'always';
          else delete store[place];
        }
        return json({ ok: true, reference_consent: { ...store } });
      }
      if (pathname === '/api/meetings/session') {
        return json({ ok: true, session: currentSession });
      }
      if (pathname === '/api/meetings/transcribe') {
        const body = route.request().postDataJSON();
        transcribeCalls.push({ account: currentAccount, body });
        const required = ['codex', 'opencode'];
        const store = consentByAccount[currentAccount] || {};
        const missing = required.filter((p) => store[p] !== 'always');
        const rc = body.reference_consent;
        if (missing.length > 0 && !rc) {
          return json({
            ok: false,
            block: 'reference-consent-required',
            choice: 'spark',
            places: required,
            missing_places: missing,
            error: '사내 자료를 AI에 보낼지 확인해 주세요.',
          }, 409);
        }
        if (rc && rc.decision === 'always') {
          for (const place of required) store[place] = 'always';
        }
        return json({ ok: true, job_id: `job-${transcribeCalls.length}` }, 202);
      }
      return json({ ok: true });
    });

    await page.goto(`${base}/reference-consent`);
    await page.waitForFunction(() => !!window.loadAuthorChoices);
    await page.evaluate(async (sess) => {
      await window.loadAuthorChoices();
      window.noteStore.set({
        sid: sess.session_id,
        loaded: true,
        info: { ...window.noteStore.get().info, authorModel: 'spark' },
      });
      window.pastStore.set({ viewSid: sess.session_id, selected: sess, sessions: [sess] });
      window.wsStore().set({ sid: sess.session_id, lastFetchStage: '', lastJobStage: '' });
    }, currentSession);

    await page.getByRole('button', { name: '세부 설정' }).click();
    const consentSelect = page.locator('#note-reference-consent');
    await consentSelect.waitFor();
    assert.equal(await consentSelect.inputValue(), 'ask');
    await page.getByText('보내는 곳: codex, opencode').waitFor();
    await page.keyboard.press('Escape');

    await page.locator('[data-make-minutes]').click();
    const dialog = page.getByRole('dialog');
    await dialog.getByText('사내 자료를 AI에 보낼까요?').waitFor();
    await dialog.getByText('보내는 곳: codex, opencode').waitFor();
    await dialog.getByRole('button', { name: '보내기', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(transcribeCalls.length, 2);
    assert.deepEqual(transcribeCalls[1].body.reference_consent, { decision: 'once', places: ['codex', 'opencode'] });

    await page.locator('[data-make-minutes]').click();
    await dialog.getByText('사내 자료를 AI에 보낼까요?').waitFor();
    await dialog.getByRole('button', { name: '보내고 다시 묻지 않기', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(transcribeCalls.length, 4);
    assert.deepEqual(transcribeCalls[3].body.reference_consent, { decision: 'always', places: ['codex', 'opencode'] });

    await page.locator('[data-make-minutes]').click();
    for (let i = 0; i < 40 && transcribeCalls.length < 5; i++) await page.waitForTimeout(50);
    assert.equal(transcribeCalls.length, 5);
    assert.equal(await dialog.count(), 0);

    await page.getByRole('button', { name: '세부 설정' }).click();
    assert.equal(await consentSelect.inputValue(), 'always');
    await consentSelect.selectOption('ask');
    for (let i = 0; i < 40 && consentCalls.length < 1; i++) await page.waitForTimeout(50);
    assert.deepEqual(consentCalls[0].body, { places: ['codex', 'opencode'], mode: 'ask' });
    await page.keyboard.press('Escape');

    await page.locator('[data-make-minutes]').click();
    await dialog.getByText('사내 자료를 AI에 보낼까요?').waitFor();
    await dialog.getByRole('button', { name: '자료 없이 만들기', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(transcribeCalls.length, 7);
    assert.deepEqual(transcribeCalls[6].body.reference_consent, { decision: 'without', places: ['codex', 'opencode'] });

    consentByAccount.alice = { codex: 'always', opencode: 'always' };
    currentAccount = 'bob';
    await page.evaluate(async () => { await window.loadAuthorChoices(); });
    await page.getByRole('button', { name: '세부 설정' }).click();
    assert.equal(await consentSelect.inputValue(), 'ask');
    await page.keyboard.press('Escape');
    await page.locator('[data-make-minutes]').click();
    await dialog.getByText('사내 자료를 AI에 보낼까요?').waitFor();
    await dialog.getByRole('button', { name: '보내기', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    await page.waitForFunction(() => !window.pastStore.get().retrying);
    assert.equal(transcribeCalls.at(-1).account, 'bob');
    assert.equal(transcribeCalls.at(-1).body.reference_consent.decision, 'once');

    currentAccount = 'bob';
    currentSession = {
      ...currentSession,
      session_id: 'demo-guest-stop-1',
      awaiting_reference_consent: true,
    };
    await page.evaluate((sess) => {
      window.noteStore.set({ sid: sess.session_id, loaded: true, info: { ...window.noteStore.get().info, authorModel: 'spark' } });
      window.pastStore.set({ viewSid: sess.session_id, selected: sess, sessions: [sess] });
      window.wsStore().set({ sid: sess.session_id, lastFetchStage: 'transcript_completed', lastJobStage: 'transcript_completed' });
    }, currentSession);
    await page.getByText('녹취록을 만들었습니다').waitFor();
    await page.getByText(/사내 자료를 AI에 보낼지 확인이 필요해 녹취까지 먼저 만들었습니다/).waitFor();
    await page.locator('[data-make-minutes]').first().click();
    await dialog.getByText('사내 자료를 AI에 보낼까요?').waitFor();
    await dialog.getByRole('button', { name: '보내기', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(transcribeCalls.at(-1).body.session_id, 'demo-guest-stop-1');
    assert.equal(transcribeCalls.at(-1).body.reference_consent.decision, 'once');

    await page.getByRole('button', { name: '세부 설정' }).click();
    await page.locator('#note-author-model').selectOption('gemini');
    await page.locator('[data-reference-search="none"]').getByText('사내 자료 검색 없음').waitFor();
    assert.equal(await consentSelect.count(), 0);

    assert.deepEqual(errors, []);
    console.log('PASS reference-consent browser flows: dropdown, 3 choices, account switch, guest-stop owner resume, no-company-search');
  } finally {
    await browser?.close();
    await server?.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

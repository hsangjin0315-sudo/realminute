const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const BASE_STATE = {
  step: 0, completed_at: null, skipped_steps: [], display_name: '', org_name: '',
  ai: { transcription: { mode: 'local' } }, authoring_consent: null,
};

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-onboarding-regression-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    fs.writeFileSync(entry, `import { createRoot } from 'react-dom/client';
import { useState } from 'react';
import '../../src/app.css';
import { FirstRunDialog } from '../../src/features/onboarding/FirstRunDialog.tsx';
import { SettingsDialog } from '../../src/features/onboarding/SettingsDialog.tsx';
import { ConfirmHost } from '../../src/ui/confirm.tsx';
import { firstRunStore } from '../../src/features/onboarding/first-run.ts';
import { sourceStore } from '../../src/features/onboarding/source-folder.ts';
Object.assign(window, { firstRunStore, sourceStore });
function App() {
  const [open, setOpen] = useState(false);
  Object.assign(window, { setSettingsOpen: setOpen });
  return <><FirstRunDialog /><SettingsDialog open={open} onOpenChange={setOpen} /><ConfirmHost /></>;
}
createRoot(document.getElementById('app')).render(<App />);`);
    const { createServer } = await import('vite');
    server = await createServer({ root, cacheDir: path.join(owned, 'vite'), server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

    const sent = [];
    const errors = [];
    const state = { ...structuredClone(BASE_STATE) };
    const db = { supported: true, reason: '', stored: false, host: '', port: 5432, dbname: '', user: '', send_to: '' };
    const source = { supported: true, folder: '', semantic: true, state: 'ready' };
    let wikiDir = '';

    const newPage = async () => {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
      const page = await context.newPage();
      page.on('pageerror', (error) => errors.push(error.message));
      await page.addInitScript(() => {
        window.realminuteDesktop = {
          chooseWikiDir: async () => ({ ok: true, dir: '/demo/wiki' }),
          chooseSourceDir: async () => ({ ok: true, dir: '/demo/docs' }),
        };
      });
      await page.route('**/*', async (route) => {
        const { pathname } = new URL(route.request().url());
        if (pathname === '/firstrun') return route.fulfill({ contentType: 'text/html', body: await server.transformIndexHtml(pathname,
          `<html><body><div id="app" data-onboarding="1" data-features="wiki wiki-menu"></div><script type="module" src="${entryUrl}"></script></body></html>`) });
        if (!pathname.startsWith('/api/')) return route.continue();
        const method = route.request().method();
        const body = method === 'GET' ? null : route.request().postDataJSON();
        if (method !== 'GET') sent.push({ url: pathname, method, body });
        const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
        if (pathname === '/api/onboarding') {
          if (body) {
            const { complete, ai, ...rest } = body;
            Object.assign(state, rest);
            if (complete) state.completed_at = '2030-01-01T00:00:00Z';
            if (ai) Object.assign(state.ai.transcription, ai.transcription);
          }
          return json({ ok: true, onboarding: structuredClone(state), has_meetings: false,
            storage: { dir: '/demo', free_bytes: 1, can_change: true }, sends_audio: state.ai.transcription.mode === 'api' });
        }
        if (pathname === '/api/ai-keys') return json({ ok: true, supported: true, reason: '', stored: false });
        if (pathname === '/api/ai-tools') return json({ ok: true, tools: [
          { id: 'claude', name: 'Claude Code', installed: true, ready: true, reason: '', warning: '' },
        ] });
        if (pathname === '/api/authoring-choices') return json({ ok: true, voice: [], choices: [], settings: { personal: false, readable: true, default: '', items: [] } });
        if (pathname === '/api/wiki-folder') {
          if (body) wikiDir = body.dir ?? '';
          return json({ ok: true, dir: wikiDir });
        }
        if (pathname === '/api/source-folder') {
          if (method === 'DELETE') Object.assign(source, { folder: '', state: 'ready' });
          else if (body?.dir) Object.assign(source, { folder: body.dir, semantic: body.semantic ?? source.semantic });
          else if (body?.semantic !== undefined) source.semantic = body.semantic;
          return json({ ok: true, ...structuredClone(source) });
        }
        if (pathname === '/api/database') {
          if (method === 'DELETE') Object.assign(db, { stored: false, host: '', dbname: '', user: '', send_to: '' });
          else if (body) Object.assign(db, { ...body, stored: true, send_to: state.authoring_consent?.provider ?? '' });
          return json({ ok: true, ...structuredClone(db) });
        }
        if (pathname === '/api/database/test') return json({ ok: true, read_only: true });
        if (pathname === '/api/authoring') {
          if (body) Object.assign(state, { authoring_consent: body.provider === 'extractive' ? null : { provider: body.provider, auto: !!body.auto } });
          return json({ ok: true, onboarding: structuredClone(state), has_meetings: false,
            storage: { dir: '/demo', free_bytes: 1, can_change: true }, sends_audio: false });
        }
        return json({ ok: true });
      });
      await page.goto(`${base}/firstrun`);
      await page.waitForFunction(() => !!window.firstRunStore);
      return { context, page };
    };

    Object.assign(state, structuredClone(BASE_STATE), {
      step: 3, completed_at: '2030-01-01T00:00:00Z', skipped_steps: [],
      display_name: '김하늘', org_name: '예시상사', authoring_consent: { provider: 'gemini', auto: false },
    });
    {
      const { context, page } = await newPage();
      await page.evaluate(() => window.setSettingsOpen(true));
      const settings = page.getByRole('dialog', { name: '자료·연결 설정' });
      await settings.waitFor();
      await settings.getByRole('radio', { name: '데이터베이스' }).click();
      const fill = async () => {
        await settings.getByLabel('주소').fill('db.example.com');
        await settings.getByLabel('포트').fill('5432');
        await settings.getByLabel('데이터베이스 이름').fill('rm_connect');
        await settings.getByLabel('계정').fill('rm_reader');
        await settings.getByLabel('비밀번호').fill('demo-secret');
      };
      await fill();
      await settings.getByRole('button', { name: '연결 시험' }).click();
      await settings.getByText('연결됨 · 읽기 전용 확인').waitFor();
      await settings.getByRole('radio', { name: '위키 폴더' }).click();
      await settings.getByRole('radio', { name: '데이터베이스' }).click();
      assert.equal(await settings.getByLabel('주소').inputValue(), 'db.example.com');
      assert.equal(await settings.getByLabel('데이터베이스 이름').inputValue(), 'rm_connect');
      assert.equal(await settings.getByLabel('계정').inputValue(), 'rm_reader');
      assert.equal(await settings.getByLabel('비밀번호').inputValue(), 'demo-secret');
      assert.equal(await settings.getByText('연결됨 · 읽기 전용 확인').count(), 1);
      assert.equal(sent.filter((call) => call.url === '/api/database').length, 0);

      await settings.getByRole('button', { name: '닫기' }).click();
      await settings.waitFor({ state: 'detached' });
      await page.evaluate(() => window.setSettingsOpen(true));
      await settings.waitFor();
      await settings.getByRole('radio', { name: '데이터베이스' }).click();
      assert.equal(await settings.getByLabel('주소').inputValue(), 'db.example.com');
      assert.equal(await settings.getByLabel('비밀번호').inputValue(), 'demo-secret');

      await settings.getByRole('radio', { name: '위키 폴더' }).click();
      await settings.getByText('경로 직접 입력').click();
      const wiki = settings.getByLabel('위키 폴더 경로');
      await wiki.fill('/demo/unsaved-path');
      await settings.getByRole('radio', { name: '자료 폴더' }).click();
      await settings.getByRole('button', { name: '작성 AI 고르러 가기' }).click();
      const ai = page.getByRole('dialog', { name: '첫 설정' });
      await ai.getByText('2 / 3 · AI 고르기').waitFor();
      await page.keyboard.press('Escape');
      await ai.waitFor({ state: 'detached' });
      await settings.getByRole('radio', { name: '위키 폴더' }).click();
      await settings.getByText('경로 직접 입력').click();
      assert.equal(await wiki.inputValue(), '/demo/unsaved-path');
      assert.equal(wikiDir, '');
      await settings.getByRole('button', { name: '위키 폴더 저장' }).click();
      await settings.getByText('/demo/unsaved-path', { exact: true }).waitFor();
      assert.equal(wikiDir, '/demo/unsaved-path');
      await settings.getByRole('radio', { name: '데이터베이스' }).click();
      assert.equal(await settings.getByLabel('비밀번호').inputValue(), 'demo-secret');

      await settings.getByLabel('주소').fill('');
      await settings.getByLabel('데이터베이스 이름').fill('');
      await settings.getByLabel('계정').fill('');
      await settings.getByLabel('비밀번호').fill('');
      assert.equal(await settings.getByText('연결됨 · 읽기 전용 확인').count(), 0, 'empty form must not keep an old success');
      const storage = await page.evaluate(() => ({ ...localStorage }));
      assert.equal(JSON.stringify(storage).includes('demo-secret'), false);
      assert.equal(JSON.stringify(sent.filter((call) => call.url === '/api/onboarding')).includes('demo-secret'), false, 'password is never stored in onboarding state');
      await context.close();
    }

    Object.assign(state, structuredClone(BASE_STATE), {
      step: 3, completed_at: '2030-01-01T00:00:00Z', skipped_steps: [], authoring_consent: null,
    });
    {
      const { context, page } = await newPage();
      await page.evaluate(() => window.setSettingsOpen(true));
      const settings = page.getByRole('dialog', { name: '자료·연결 설정' });
      await settings.getByRole('radio', { name: '자료 폴더' }).click();
      await settings.getByRole('button', { name: '작성 AI 고르러 가기' }).click();
      const firstRun = page.getByRole('dialog', { name: '첫 설정' });
      await firstRun.getByText('2 / 3 · AI 고르기').waitFor();
      assert.equal(await firstRun.getByText('하던 설정이 있습니다').count(), 0);
      assert.equal(await firstRun.getByRole('heading', { name: '작성 AI' }).isVisible(), true);
      assert.equal(sent.filter((call) => call.url === '/api/onboarding').length, 0);
      await page.keyboard.press('Escape');
      await firstRun.waitFor({ state: 'detached' });
      assert.equal(await settings.getByRole('button', { name: '작성 AI 고르러 가기' }).isVisible(), true);
      await context.close();
    }

    for (const [legacyStep, skipped, title, stepLabel, action, expectedSent] of [
      [1, [], '기본 설정', '1 / 3 · 기본 설정', '이어 하기', false],
      [2, [], 'AI 고르기', '2 / 3 · AI 고르기', '이어 하기', false],
      [1, ['storage'], '기본 설정', '1 / 3 · 기본 설정', '이어 하기', false],
      [2, ['storage', 'profile'], 'AI 고르기', '2 / 3 · AI 고르기', '이어 하기', false],
      [3, ['storage', 'profile', 'ai'], '다른 기기 접속', '3 / 3 · 다른 기기 접속', '이어 하기', false],
      [4, ['storage', 'profile', 'ai', 'data'], '다른 기기 접속', '3 / 3 · 다른 기기 접속', '모두 건너뛰고 시작', true],
    ]) {
      Object.assign(state, structuredClone(BASE_STATE), { step: legacyStep, skipped_steps: [...skipped] });
      state.onboarding_version = 1;
      const { context, page } = await newPage();
      const firstRun = page.getByRole('dialog', { name: '첫 설정' });
      await firstRun.getByText(`「${title}」 단계부터 이어 합니다.`).waitFor();
      const before = sent.filter((call) => call.url === '/api/onboarding').length;
      await firstRun.getByRole('button', { name: action }).click();
      if (expectedSent) {
        await firstRun.waitFor({ state: 'detached' });
        assert.equal(state.skipped_steps.includes('phone'), true, `legacy step ${legacyStep} skip all records phone`);
        assert.ok(sent.length > before);
      } else {
        await firstRun.getByText(stepLabel).waitFor();
        assert.equal(sent.filter((call) => call.url === '/api/onboarding').length, before);
      }
      await context.close();
    }

    Object.assign(state, structuredClone(BASE_STATE));
    {
      const { context, page } = await newPage();
      const firstRun = page.getByRole('dialog', { name: '첫 설정' });
      await firstRun.getByLabel('사용자 이름').fill('김하늘');
      await firstRun.getByRole('button', { name: '다음' }).click();
      await firstRun.getByText('2 / 3 · AI 고르기').waitFor();
      assert.equal(state.step_layout, 'three');
      await page.reload();
      await firstRun.getByText('「AI 고르기」 단계부터 이어 합니다.').waitFor();
      await firstRun.getByRole('button', { name: '이어 하기' }).click();
      await firstRun.getByText('2 / 3 · AI 고르기').waitFor();
      await context.close();
    }

    assert.deepEqual(errors, []);
    console.log('onboarding regression (db draft, AI jump, step resume): ok');
  } finally {
    await browser?.close();
    await server?.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});

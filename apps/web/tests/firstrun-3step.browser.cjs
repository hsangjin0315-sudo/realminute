const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-firstrun-'));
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
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const errors = [];
    const sent = [];
    const state = {
      step: 0, completed_at: null, skipped_steps: [], display_name: '', org_name: '',
      ai: { transcription: { mode: 'local' } }, authoring_consent: null,
    };
    const db = { supported: true, reason: '', stored: false, host: '', port: 5432, dbname: '', user: '', send_to: '' };
    const source = { supported: true, folder: '', semantic: true, state: 'ready' };
    let wikiDir = '';
    page.on('pageerror', (error) => errors.push(error.message));
    await page.addInitScript(() => {
      window.realminuteDesktop = {
        chooseWikiDir: async () => ({ ok: true, dir: '/demo/wiki' }),
        chooseSourceDir: async () => ({ ok: true, dir: '/demo/docs' }),
        chooseModelFile: async () => ({ ok: true, file: '/demo/model.gguf' }),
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
        { id: 'codex', name: 'Codex', installed: false, ready: false, reason: '설치되지 않음', warning: '' },
      ] });
      if (pathname === '/api/authoring-choices') return json({ ok: true, voice: [], choices: [], settings: { personal: false, readable: true, default: '', items: [] } });
      if (pathname === '/api/wiki-folder') {
        if (body) wikiDir = body.dir ?? '';
        return json({ ok: true, dir: wikiDir });
      }
      if (pathname === '/api/source-folder') {
        if (method === 'DELETE') Object.assign(source, { folder: '', state: 'ready' });
        else if (body?.dir) Object.assign(source, { folder: body.dir, semantic: body.semantic ?? source.semantic });
        else if (body?.model) Object.assign(source, { state: 'ready' });
        else if (body?.semantic !== undefined) source.semantic = body.semantic;
        return json({ ok: true, ...structuredClone(source) });
      }
      if (pathname === '/api/database') {
        if (method === 'DELETE') Object.assign(db, { stored: false, host: '', dbname: '', user: '', send_to: '' });
        else if (body?.reconfirm) Object.assign(db, { send_to: body.reconfirm, stored: true });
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

    const dialog = page.getByRole('dialog', { name: '첫 설정' });
    await dialog.waitFor();
    await dialog.getByText('1 / 3 · 기본 설정').waitFor();
    assert.equal(await dialog.getByLabel('사용자 이름').isVisible(), true);
    assert.equal(await dialog.getByLabel('조직 이름').isVisible(), true);
    for (const hidden of ['위키 폴더', '자료 폴더', '데이터베이스', 'PostgreSQL', '경로 직접 입력']) {
      assert.equal(await dialog.getByText(hidden, { exact: false }).count(), 0, `first step must not show ${hidden}`);
    }

    await dialog.getByLabel('사용자 이름').fill('김하늘');
    await dialog.getByLabel('조직 이름').fill('예시상사');
    await dialog.getByRole('button', { name: '다음' }).click();
    await dialog.getByText('2 / 3 · AI 고르기').waitFor();
    await dialog.getByText('Claude Code').first().waitFor();
    assert.equal(await dialog.getByText('Claude Code').first().isVisible(), true);
    assert.equal(await dialog.getByText('Codex').first().isVisible(), false, 'uninstalled tool is collapsed');
    assert.equal(await dialog.locator('details', { hasText: '설치하지 않은 구독 도구 보기' }).evaluate((el) => el.open), false);
    await dialog.getByRole('radio', { name: '로컬(보안)' }).click();
    const localDetails = dialog.locator('details', { hasText: '로컬 AI 주소와 모델 이름 직접 입력' });
    assert.equal(await localDetails.evaluate((el) => el.open), false, 'local AI address input is collapsed');
    assert.equal(await dialog.getByLabel('로컬 AI 주소').isVisible(), false);
    await localDetails.locator('summary').click();
    assert.equal(await dialog.getByLabel('로컬 AI 주소').isVisible(), true);
    await localDetails.locator('summary').click();

    await dialog.getByRole('button', { name: '다음' }).click();
    await dialog.getByText('3 / 3 · 다른 기기 접속').waitFor();
    await dialog.getByRole('button', { name: '마치기' }).click();
    await dialog.waitFor({ state: 'detached' });
    assert.ok(state.completed_at);
    assert.equal(state.display_name, '김하늘');

    await page.evaluate(() => window.firstRunStore.set({
      saved: { ...window.firstRunStore.get().saved, authoring_consent: { provider: 'gemini', auto: false } },
    }));
    await page.evaluate(() => window.setSettingsOpen(true));
    const settings = page.getByRole('dialog', { name: '자료·연결 설정' });
    await settings.waitFor();
    const connectionStatus = settings.locator('dl[aria-label="위키 연결 상태"]');
    const readStatus = connectionStatus.locator('div').first().locator('dd');
    const writeStatus = connectionStatus.locator('div').nth(1).locator('dd');
    await connectionStatus.waitFor();
    assert.equal(await connectionStatus.getByText('자료 참고(읽기)').isVisible(), true);
    assert.equal(await connectionStatus.getByText('위키 올리기(쓰기)').isVisible(), true);
    assert.equal(await readStatus.textContent(), '연결 안 됨');
    assert.equal(await writeStatus.textContent(), '꺼짐');
    assert.equal(await settings.getByRole('button', { name: '폴더 고르기' }).isVisible(), true);
    assert.equal(await settings.locator('details', { hasText: '경로 직접 입력' }).evaluate((el) => el.open), false);
    assert.equal(await settings.getByLabel('위키 폴더 경로').isVisible(), false);
    await settings.getByRole('button', { name: '폴더 고르기' }).click();
    assert.equal(wikiDir, '/demo/wiki');
    await page.waitForFunction(() => window.firstRunStore.get().wikiDir === '/demo/wiki');
    assert.equal(await readStatus.textContent(), '연결 안 됨');
    assert.equal(await writeStatus.textContent(), '연결됨');

    await settings.getByRole('radio', { name: '자료 폴더' }).click();
    await settings.getByRole('button', { name: '폴더 고르기' }).waitFor();
    assert.equal(await settings.getByRole('button', { name: '폴더 고르기' }).isVisible(), true);
    assert.equal(await settings.locator('details', { hasText: '경로 직접 입력' }).evaluate((el) => el.open), false);
    await settings.getByRole('button', { name: '폴더 고르기' }).click();
    await page.waitForFunction(() => window.sourceStore.get().source?.folder === '/demo/docs');
    await settings.getByRole('radio', { name: '위키 폴더' }).click();
    assert.equal(await readStatus.textContent(), '연결됨');
    assert.equal(await writeStatus.textContent(), '연결됨');
    await page.evaluate(() => window.sourceStore.set({ source: { supported: true, folder: '/demo/docs', semantic: true, state: 'unreachable' } }));
    assert.equal(await readStatus.textContent(), '연결 안 됨');
    await page.evaluate(() => window.sourceStore.set({ source: { supported: true, folder: '/demo/docs', semantic: true, state: 'ready' } }));
    assert.equal(await readStatus.textContent(), '연결됨');
    for (const connected of [false, true]) {
      await settings.getByRole('button', { name: '닫기', exact: true }).last().click();
      await settings.waitFor({ state: 'detached' });
      await page.route('**/api/wiki-folder', (route) =>
        route.fulfill({ json: { ok: true, dir: wikiDir, connected } }), { times: 1 });
      await page.evaluate(() => window.setSettingsOpen(true));
      await settings.getByText(wikiDir, { exact: true }).waitFor();
      await writeStatus.filter({ hasText: connected ? '연결됨' : '연결 안 됨' }).waitFor();
      assert.equal(await readStatus.textContent(), '연결됨');
    }
    await settings.getByRole('radio', { name: '자료 폴더' }).click();
    await page.evaluate(() => window.sourceStore.set({ source: { supported: true, folder: '/demo/docs', semantic: true, state: 'missing_model' } }));
    const advanced = settings.locator('details', { hasText: '고급 · 오프라인 모델 파일 반입' });
    await advanced.waitFor();
    assert.equal(await advanced.evaluate((el) => el.open), false, 'offline model import stays collapsed');
    assert.equal(await settings.getByLabel('모델 파일 경로').isVisible(), false);
    await advanced.locator('summary').click();
    await settings.getByRole('button', { name: '모델 파일 고르기' }).click();
    await page.waitForFunction(() => window.sourceStore.get().source?.state === 'ready');

    await settings.getByRole('radio', { name: '데이터베이스' }).click();
    await settings.getByLabel('주소').fill('db.example.com');
    await settings.getByLabel('포트').fill('5432');
    await settings.getByLabel('데이터베이스 이름').fill('rm_connect');
    await settings.getByLabel('계정').fill('rm_reader');
    await settings.getByLabel('비밀번호').fill('demo-secret');
    await settings.getByRole('button', { name: '연결 시험' }).click();
    await settings.getByText('연결됨 · 읽기 전용 확인').waitFor();
    await settings.getByRole('button', { name: '저장' }).click();
    const confirm = page.getByRole('dialog', { name: '데이터베이스 문서 발췌를 보낼까요?' });
    await confirm.waitFor();
    await confirm.getByRole('button', { name: '연결 저장' }).click();
    await settings.getByRole('button', { name: '연결 끊기' }).click();
    const disconnect = page.getByRole('dialog', { name: '데이터베이스 연결을 끊을까요?' });
    await disconnect.waitFor();
    await disconnect.getByRole('button', { name: '연결 끊기' }).click();
    await page.waitForFunction(() => !window.firstRunStore.get().dbConnected);

    await page.evaluate(() => window.firstRunStore.set({
      saved: { ...window.firstRunStore.get().saved, authoring_consent: { provider: 'claude', auto: false } },
      dbConnected: true, dbSendTo: 'gemini', db: { supported: true, reason: '', stored: true,
        host: 'db.example.com', port: 5432, dbname: 'rm_connect', user: 'rm_reader', send_to: 'gemini' },
    }));
    await settings.getByRole('button', { name: '지금 작성 AI에 보내기 허용' }).click();
    const reconfirm = page.getByRole('dialog', { name: '데이터베이스 문서 발췌를 보낼까요?' });
    await reconfirm.waitFor();
    assert.match(await reconfirm.textContent(), /Anthropic/);
    await reconfirm.getByRole('button', { name: '보내기 허용' }).click();
    await page.waitForFunction(() => window.firstRunStore.get().dbSendTo === 'claude');
    assert.equal(sent.some((call) => call.url === '/api/database' && call.body?.reconfirm === 'claude' && call.body?.consent === true), true);
    assert.deepEqual(errors, []);
    console.log('firstrun 3-step + settings: ok');
  } finally {
    await browser?.close();
    await server?.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const { strFromU8, strToU8, unzipSync, zipSync } = require('fflate');

const root = path.resolve(__dirname, '..');
const scratch = path.join(root, '.rmh');
const principal = 'a'.repeat(64);
const otherPrincipal = 'b'.repeat(64);
const phrase = 'synthetic example phrase';
const minutes = '# 가상 운영 회의\n2026-12-22\n\n가상 안건 하나\n';

(async () => {
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'form-flow-'));
  let server;
  let browser;
  const requests = [];
  const state = { principal, download: 'allow', profile: 'allow' };
  try {
    fs.writeFileSync(path.join(owned, 'entry.tsx'), `import { createRoot } from 'react-dom/client';
import FormExport from '../../src/features/workspace/FormExport.tsx';
import '../../src/app.css';
createRoot(document.getElementById('app')).render(<FormExport sid="synthetic-session" version={1} variant="main" confirmed="" />);`);
    const { createServer } = await import('vite');
    server = await createServer({
      root,
      cacheDir: path.join(owned, 'vite'),
      server: { host: '127.0.0.1', port: 0, fs: { allow: [root, fs.realpathSync(path.join(root, 'node_modules'))] } },
    });
    await server.listen();
    const url = `http://127.0.0.1:${server.httpServer.address().port}/form-flow`;
    const entry = `/${path.relative(root, path.join(owned, 'entry.tsx')).split(path.sep).join('/')}`;
    browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({ acceptDownloads: true });
    const page = await context.newPage();
    await page.route('**/api/meetings/**', async (route) => {
      const target = route.request().url();
      requests.push(target);
      if (target.includes('/device-profile')) {
        if (state.profile === '401') return route.fulfill({ status: 401, body: 'unauthorized' });
        if (state.profile === 'anon') return route.fulfill({ json: { principal: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855' } });
        return route.fulfill({ json: { principal: state.principal } });
      }
      if (target.includes('/minutes/download')) {
        if (state.download === '401') return route.fulfill({ status: 401, body: 'unauthorized' });
        if (state.download === '403') return route.fulfill({ status: 403, body: 'forbidden' });
        if (state.download === '500') return route.fulfill({ status: 500, json: { ok: false, error: 'synthetic renderer outage' } });
        return route.fulfill({ status: 200, contentType: 'text/markdown; charset=utf-8', body: minutes });
      }
      return route.fulfill({ status: 404, body: 'not found' });
    });
    await page.route(url, async (route) => route.fulfill({
      contentType: 'text/html',
      body: await server.transformIndexHtml('/form-flow', `<html><body><div id="app"></div><script type="module" src="${entry}"></script></body></html>`),
    }), { times: 1 });
    await page.goto(url);
    const status = page.getByRole('status');
    const store = () => page.evaluate(() => Object.entries(localStorage));

    const badFile = path.join(owned, 'not-a-form.hwpx');
    fs.writeFileSync(badFile, 'synthetic invalid bytes');
    await page.getByLabel('내 양식 불러오기').setInputFiles(badFile);
    await status.filter({ hasText: 'HWP·HWPX 양식 파일을 읽지 못했습니다' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '가상 예시 파일로 검토' }).count(), 0);

    const exampleBytes = await page.evaluate(async () => Array.from((await import('/src/lib/hangul/index.ts')).sample()));
    const unpacked = unzipSync(new Uint8Array(exampleBytes));
    const section = 'Contents/section0.xml';
    const protectedFile = path.join(owned, 'protected-label.hwpx');
    fs.writeFileSync(protectedFile, zipSync({ ...unpacked, [section]: strToU8(strFromU8(unpacked[section]).replace('>회의명<', '>결재<')) }));
    await page.getByLabel('내 양식 불러오기').setInputFiles(protectedFile);
    await status.filter({ hasText: '결재 영역 확인에 실패해 중단했습니다' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '가상 예시 파일로 검토' }).count(), 0);

    await page.getByRole('button', { name: '기본 견본으로 시작' }).click();
    await page.getByRole('button', { name: '명확한 항목 한꺼번에 확인' }).waitFor();
    await page.getByRole('button', { name: '명확한 항목 한꺼번에 확인' }).click();
    const [example] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '가상 예시 파일로 검토' }).click(),
    ]);
    assert.equal(example.suggestedFilename(), '가상-예시.hwpx');

    await page.locator('select').nth(1).selectOption('custom');
    assert.equal(await page.getByRole('button', { name: '이번 회의에만 승인' }).count(), 0);
    await page.getByRole('button', { name: '명확한 항목 한꺼번에 확인' }).click();
    await page.getByRole('button', { name: '가상 예시 파일로 검토' }).click();
    await page.waitForEvent('download');

    await page.getByLabel('나만 사용하는 기기에서 암호화 저장 허용').click();
    await page.getByLabel('양식 암호 (12자 이상)').waitFor();
    await page.getByLabel('양식 암호 (12자 이상)').fill('short');
    await page.getByRole('button', { name: '연결 승인하고 새 버전 저장' }).click();
    await status.filter({ hasText: '양식 암호를 12자 이상 입력해 주세요' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '연결 승인하고 새 버전 저장' }).isVisible(), true);

    await page.getByLabel('양식 암호 (12자 이상)').fill(phrase);
    await page.getByRole('button', { name: '연결 승인하고 새 버전 저장' }).click();
    await status.filter({ hasText: '양식을 저장했습니다' }).waitFor();
    const saved = await store();
    assert.equal(saved.length, 1);
    assert.ok(saved[0][0].startsWith('minutes-forms/2/' + principal + '/'));
    assert.ok(!saved[0][1].includes('가상 운영 회의') && !saved[0][1].includes('date'));

    assert.equal(await page.getByRole('button', { name: '복제해서 수정' }).isVisible(), true);
    await page.getByRole('button', { name: '복제해서 수정' }).click();
    assert.equal(await page.getByRole('button', { name: '가상 예시 파일로 검토' }).isVisible(), true);
    assert.equal((await store()).length, 1);

    await page.getByLabel('양식 암호 (12자 이상)').fill('wrong passphrase!!');
    await page.getByLabel('승인한 양식 불러오기').selectOption({ index: 1 });
    await status.filter({ hasText: '로그인 계정과 양식 암호를 확인해 주세요' }).waitFor();
    await page.getByLabel('나만 사용하는 기기에서 암호화 저장 허용').click();
    await page.getByLabel('양식 암호 (12자 이상)').waitFor();
    await page.getByLabel('양식 암호 (12자 이상)').fill(phrase);
    await page.getByLabel('승인한 양식 불러오기').selectOption({ index: 1 });
    await page.getByRole('button', { name: '복제해서 수정' }).waitFor();

    state.download = '500';
    await page.getByRole('button', { name: '판본 1 기록용 미리보기' }).click();
    await status.filter({ hasText: '선택한 판본을 읽지 못했습니다' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '이 값으로 HWPX 받기' }).count(), 0);
    state.download = 'allow';
    await page.getByRole('button', { name: '판본 1 기록용 미리보기' }).click();
    await page.getByRole('button', { name: '이 값으로 HWPX 받기' }).waitFor();

    const trailing = page.getByLabel('이번 파일에서 마지막 줄바꿈 하나를 빈 문단으로 만들지 않기');
    assert.equal(await trailing.isVisible(), true);
    const [plain] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '이 값으로 HWPX 받기' }).click(),
    ]);
    const plainPath = path.join(owned, 'plain.hwpx');
    await plain.saveAs(plainPath);
    await trailing.check();
    const [trimmed] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '이 값으로 HWPX 받기' }).click(),
    ]);
    const trimmedPath = path.join(owned, 'trimmed.hwpx');
    await trimmed.saveAs(trimmedPath);
    const plainXml = strFromU8(unzipSync(fs.readFileSync(plainPath))[section]);
    const trimmedXml = strFromU8(unzipSync(fs.readFileSync(trimmedPath))[section]);
    assert.equal((plainXml.match(/<hp:p[ >]/g) || []).length, (trimmedXml.match(/<hp:p[ >]/g) || []).length + 1);
    assert.ok(plainXml.includes('<hp:t/>') && trimmedXml.includes('>가상 안건 하나<'));
    assert.equal(plain.suggestedFilename(), trimmed.suggestedFilename());

    state.profile = 'anon';
    await page.getByRole('button', { name: '이 값으로 HWPX 받기' }).click();
    await status.filter({ hasText: '로그인 계정을 다시 확인해 주세요' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '이 값으로 HWPX 받기' }).count(), 0);
    state.profile = 'allow';

    state.download = '403';
    await page.getByRole('button', { name: '기본 견본으로 시작' }).click();
    await page.getByRole('button', { name: '명확한 항목 한꺼번에 확인' }).waitFor();
    await page.getByRole('button', { name: '명확한 항목 한꺼번에 확인' }).click();
    await page.getByRole('button', { name: '가상 예시 파일로 검토' }).click();
    await page.waitForEvent('download');
    await page.getByRole('button', { name: '판본 1 기록용 미리보기' }).click();
    await status.filter({ hasText: '로그인 계정을 다시 확인해 주세요' }).waitFor();
    assert.equal(await page.getByRole('button', { name: '이 값으로 HWPX 받기' }).count(), 0);

    const allowed = new Set([
      `http://127.0.0.1:${server.httpServer.address().port}/api/meetings/device-profile`,
      `http://127.0.0.1:${server.httpServer.address().port}/api/meetings/minutes/download?session_id=synthetic-session&version=1&variant=main`,
    ]);
    assert.ok(requests.length > 0 && requests.every((u) => allowed.has(u)), 'unexpected outbound request');
    console.log(`PASS: form registration, approval, reuse, HWPX trailing newline and boundaries (${requests.length} gated requests)`);
  } finally {
    if (browser) await browser.close();
    if (server) await server.close();
    fs.rmSync(owned, { recursive: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

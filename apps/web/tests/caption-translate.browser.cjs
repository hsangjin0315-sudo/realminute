const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const path = require('node:path');
const { chromium } = require('playwright');

const viewerIdentity = { 'X-Synthetic-Identity': 'caption-viewer@example.com' };
const caption = '[data-caption-panel="live"]';
const marker = '합성자막';
const translatedMark = 'TRANSLATED-';
const degradedText = '일부 구간의 번역이 지연되고 있습니다. 원문 자막과 녹음은 계속됩니다.';
const haltedText = '번역 한도 또는 연결 문제로 번역을 중단했습니다. 원문 자막과 녹음은 계속됩니다.';

function holdTranslationTimeout() {
  const gate = Promise.withResolvers();
  const deadline = { release: gate.resolve, error: null };
  const fetch = window.fetch;
  window.fetch = (url, init) => {
    if (url !== '/api/meetings/captions/translation') return fetch(url, init);
    window.fetch = fetch;
    const transport = new AbortController();
    init.signal.addEventListener('abort', async () => {
      await gate.promise;
      transport.abort(init.signal.reason);
    }, { once: true });
    const pending = fetch(url, { ...init, signal: transport.signal });
    pending.catch(error => { deadline.error = error.name; });
    return pending;
  };
  return deadline;
}

async function main() {
  const repo = path.resolve(__dirname, '../../..');
  const host = spawn('python3', ['server/tests/caption_results_browser_host.py', 'apps/web/dist'], {
    cwd: repo, env: { ...process.env, PYTHONPATH: path.join(repo, 'server/src'), PYTHONDONTWRITEBYTECODE: '1', MINUTES_PRETRANSCRIBE: '0' },
    stdio: ['ignore', 'pipe', 'inherit'],
  });
  const exited = once(host, 'exit');
  let browser;
  const pages = [];
  try {
    let line = '';
    for await (const part of host.stdout) {
      line += part;
      if (line.includes('\n')) break;
    }
    const { port } = JSON.parse(line);
    const base = 'http://127.0.0.1:' + port;
    const mock = { enabled: false, target: 'en', runStatus: 'active', lineStatus: 'translated' };
    const translationCalls = [];
    let interruptSnapshot = false;
    let releaseRefusal;
    const retryStarted = new Promise(resolve => { releaseRefusal = resolve; });
    const viewerTranslationCalls = [];
    const injectSnapshot = (data) => {
      if (!mock.enabled || !data || !data.snapshot) return data;
      data.snapshot.translation = {
        status: mock.runStatus,
        target_language: mock.target,
        reason: mock.runStatus === 'active' ? null : mock.runStatus,
      };
      if (Array.isArray(data.snapshot.finals)) {
        data.snapshot.finals = data.snapshot.finals.map((f) => {
          if (mock.lineStatus === 'translated') {
            return { ...f, translation: { status: 'translated', text: `${translatedMark}${f.id}`, reason: null } };
          }
          if (mock.lineStatus === 'pending') {
            return { ...f, translation: { status: 'pending', text: null, reason: null } };
          }
          return { ...f, translation: { status: 'unavailable', text: null, reason: 'busy' } };
        });
      }
      return data;
    };
    const injectViewer = (data) => {
      if (!mock.enabled || !data || !data.captions) return data;
      data.captions.translation = {
        status: mock.runStatus,
        target_language: mock.target,
        reason: mock.runStatus === 'active' ? null : mock.runStatus,
      };
      if (Array.isArray(data.captions.finals)) {
        data.captions.finals = data.captions.finals.map((f) => {
          if (mock.lineStatus === 'translated') {
            return { ...f, translation: { status: 'translated', text: `${translatedMark}${f.id}`, reason: null } };
          }
          if (mock.lineStatus === 'pending') {
            return { ...f, translation: { status: 'pending', text: null, reason: null } };
          }
          return { ...f, translation: { status: 'unavailable', text: null, reason: 'busy' } };
        });
      }
      return data;
    };
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-audio-output'] });
    const recorder = await browser.newPage({ viewport: { width: 390, height: 664 } });
    await recorder.addInitScript(() => localStorage.setItem('rm-caption-stream-enabled-v1', '1'));
    pages.push(recorder);
    const errors = [];
    recorder.on('pageerror', (error) => errors.push(error.message));
    await recorder.route('**/api/meetings/captions/translation', async (route) => {
      try {
        const body = JSON.parse(route.request().postData() || '{}');
        translationCalls.push(body);
        if (translationCalls.length === 1) {
          const refusal = await route.fetch();
          interruptSnapshot = true;
          await retryStarted;
          return await route.fulfill({ response: refusal });
        }
        if (body.target_language === null) {
          mock.enabled = false;
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ ok: true, translation: { status: 'off', target_language: null, reason: null } }),
          });
          return;
        }
        mock.enabled = true;
        mock.target = body.target_language || 'en';
        mock.runStatus = 'active';
        mock.lineStatus = 'translated';
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ ok: true, translation: { status: 'active', target_language: mock.target, reason: null } }),
        });
      } catch {}
    });
    await recorder.route('**/api/meetings/captions/snapshot', async (route) => {
      try {
        const response = await route.fetch();
        if (interruptSnapshot) {
          interruptSnapshot = false;
          assert.equal(route.request().postDataJSON().run, translationCalls[0].run);
          return await route.fulfill({ status: 502, json: { ok: false } });
        }
        const text = await response.text();
        let data;
        try {
          data = JSON.parse(text);
        } catch {
          await route.fulfill({ status: response.status(), headers: Object.fromEntries(response.headersArray().map((h) => [h.name, h.value])), body: text });
          return;
        }
        const next = injectSnapshot(data);
        await route.fulfill({
          status: response.status(),
          contentType: 'application/json',
          body: JSON.stringify(next),
        });
      } catch {}
    });
    await recorder.goto(base);
    await recorder.getByRole('button', { name: '새 회의' }).click();
    const start = recorder.locator('[data-record-start]');
    await start.waitFor();
    const sid = await recorder.locator('[data-note-sid]').getAttribute('data-note-sid');
    assert.ok(sid);
    await start.click();
    await recorder.locator(caption).getByText(marker, { exact: false }).first().waitFor({ timeout: 12000 });
    const picker = recorder.getByRole('button', { name: /^자막 번역 언어/ });
    await picker.waitFor({ timeout: 8000 });
    assert.ok((await picker.innerText()).includes('영어'));
    await picker.click();
    const search = recorder.getByLabel('번역 언어 검색');
    await search.waitFor({ timeout: 8000 });
    const listTexts = await recorder.getByRole('list', { name: '번역 언어 목록' }).locator('button[data-lang-code]').allInnerTexts();
    const sortedTexts = [...listTexts].sort((a, b) => a.localeCompare(b, 'ko'));
    assert.deepEqual(listTexts, sortedTexts, 'translation languages must be in Korean alphabetical order');
    await search.fill('러시아');
    await recorder.locator('button[data-lang-code="ru"]').waitFor({ timeout: 5000 });
    await search.fill('영어');
    const rejected = recorder.waitForResponse(r => r.url().endsWith('/captions/translation'));
    await recorder.locator('button[data-lang-code="en"]').click();
    await recorder.locator('[data-caption-panel="retrying"]').waitFor({ timeout: 3000 });
    releaseRefusal();
    const refusal = await rejected;
    assert.equal(refusal.status(), 503);
    assert.equal((await refusal.json()).block, 'caption-translation-disabled');
    const unavailable = recorder.getByText('이 서버에서는 자막 번역을 사용할 수 없습니다.');
    await unavailable.waitFor({ timeout: 3000 });
    await picker.waitFor();
    assert.equal(await unavailable.count(), 1);
    assert.equal(await picker.getAttribute('aria-label'), '자막 번역 언어, 꺼짐');
    await picker.click();
    await recorder.locator('button[data-lang-code="en"]').click();
    await recorder.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor({ timeout: 12000 });
    assert.ok(translationCalls.length >= 1);
    assert.equal(translationCalls[translationCalls.length - 1].target_language, 'en');
    await recorder.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor({ timeout: 12000 });
    const toggle = recorder.getByRole('group', { name: '자막 표시 언어' });
    await toggle.waitFor({ timeout: 8000 });
    const recorderTranslated = await recorder.locator(caption).getByRole('button', { name: '원문' }).count();
    assert.equal(recorderTranslated, 1);

    assert.equal(await unavailable.count(), 0);
    assert.equal(await picker.getAttribute('aria-label'), '자막 번역 언어, 영어');
    await toggle.getByRole('button', { name: '원문' }).click();
    await picker.click();
    await recorder.locator('button[data-lang-code="ru"]').click();
    await recorder.getByRole('button', { name: '자막 번역 언어, 러시아어', exact: true }).waitFor();
    assert.equal(await toggle.getByRole('button', { name: '번역', exact: true }).getAttribute('aria-pressed'), 'true');
    await recorder.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor();

    const viewer = await browser.newPage({ viewport: { width: 390, height: 664 }, extraHTTPHeaders: viewerIdentity });
    pages.push(viewer);
    viewer.on('pageerror', (error) => errors.push(error.message));
    await viewer.route('**/api/meetings/captions/translation', async (route) => {
      try {
        viewerTranslationCalls.push(route.request().url());
        await route.fulfill({
          status: 403,
          contentType: 'application/json',
          body: JSON.stringify({ ok: false, block: 'caption-forbidden' }),
        });
      } catch {}
    });
    await viewer.route('**/api/meetings/session?*', async (route) => {
      try {
        const url = new URL(route.request().url());
        if (url.searchParams.get('part') !== 'captions') {
          await route.continue();
          return;
        }
        const response = await route.fetch();
        const text = await response.text();
        let data;
        try {
          data = JSON.parse(text);
        } catch {
          await route.fulfill({ status: response.status(), headers: Object.fromEntries(response.headersArray().map((h) => [h.name, h.value])), body: text });
          return;
        }
        const next = injectViewer(data);
        await route.fulfill({ status: response.status(), contentType: 'application/json', body: JSON.stringify(next) });
      } catch {}
    });
    await viewer.goto(base + '/?viewer=1#past-' + sid);
    await viewer.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor({ timeout: 12000 });
    assert.ok(!(await viewer.getByLabel('번역 언어').count()), 'viewer has no recorder select');
    const viewerToggle = viewer.getByRole('group', { name: '자막 표시 언어' });
    await viewerToggle.waitFor({ timeout: 8000 });
    const callsBefore = translationCalls.length;
    await viewer.getByRole('button', { name: '원문', exact: true }).click();
    await viewer.waitForFunction((want) => {
      const section = document.querySelector('[data-caption-panel="live"]');
      return section && section.innerText.includes(want) && !section.innerText.includes('TRANSLATED-');
    }, marker + '확정-', { timeout: 12000 });
    await viewer.waitForTimeout(1100);
    assert.equal(translationCalls.length, callsBefore);
    assert.deepEqual(viewerTranslationCalls, []);
    await viewer.getByRole('button', { name: '번역', exact: true }).click();
    await viewer.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor({ timeout: 12000 });
    assert.equal(translationCalls.length, callsBefore);

    mock.lineStatus = 'pending';
    await viewer.waitForFunction(() => {
      const section = document.querySelector('[data-caption-panel="live"]');
      return section && !section.innerText.includes('TRANSLATED-');
    }, null, { timeout: 12000 });
    const pendingText = await viewer.locator(caption).innerText();
    assert.ok(pendingText.includes(marker), 'pending shows source');
    mock.lineStatus = 'unavailable';
    await viewer.waitForTimeout(1200);
    const unavailableText = await viewer.locator(caption).innerText();
    assert.ok(unavailableText.includes(marker), 'unavailable shows source');
    mock.lineStatus = 'translated';

    mock.runStatus = 'degraded';
    await viewer.locator(caption).getByText(degradedText, { exact: false }).first().waitFor({ timeout: 12000 });
    const degradedPanel = await viewer.locator(caption).innerText();
    assert.ok(degradedPanel.includes(marker) || degradedPanel.includes(translatedMark));
    mock.runStatus = 'halted';
    await viewer.locator(caption).getByText(haltedText, { exact: false }).first().waitFor({ timeout: 12000 });
    await viewer.getByRole('button', { name: '원문', exact: true }).click();
    const haltedPanel = await viewer.locator(caption).innerText();
    assert.ok(haltedPanel.includes(marker));
    assert.ok(haltedPanel.includes(haltedText));
    mock.runStatus = 'active';
    await viewer.getByRole('button', { name: '번역', exact: true }).click();
    await viewer.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor({ timeout: 12000 });

    const overflowMobile = await viewer.evaluate(() => {
      const panel = document.querySelector('[data-caption-panel="live"]');
      if (!panel) return null;
      const rect = panel.getBoundingClientRect();
      return {
        scroll: document.documentElement.scrollWidth,
        inner: window.innerWidth,
        panelScroll: panel.scrollWidth,
        panelClient: panel.clientWidth,
        rectWidth: rect.width,
      };
    });
    assert.ok(overflowMobile, 'panel measured on mobile');
    assert.ok(overflowMobile.scroll <= overflowMobile.inner + 1, JSON.stringify(overflowMobile));
    assert.ok(overflowMobile.panelScroll <= overflowMobile.panelClient + 1, JSON.stringify(overflowMobile));

    const desktop = await browser.newPage({ viewport: { width: 1280, height: 720 }, extraHTTPHeaders: viewerIdentity });
    pages.push(desktop);
    desktop.on('pageerror', (error) => errors.push(error.message));
    await desktop.route('**/api/meetings/session?*', async (route) => {
      try {
        const url = new URL(route.request().url());
        if (url.searchParams.get('part') !== 'captions') {
          await route.continue();
          return;
        }
        const response = await route.fetch();
        const data = JSON.parse(await response.text());
        const next = injectViewer(data);
        await route.fulfill({ status: response.status(), contentType: 'application/json', body: JSON.stringify(next) });
      } catch {}
    });
    await desktop.goto(base + '/?viewer=1#past-' + sid);
    await desktop.locator(caption).getByText(translatedMark, { exact: false }).first().waitFor({ timeout: 12000 });
    const overflowDesktop = await desktop.evaluate(() => ({
      scroll: document.documentElement.scrollWidth,
      inner: window.innerWidth,
    }));
    assert.ok(overflowDesktop.scroll <= overflowDesktop.inner + 1, JSON.stringify(overflowDesktop));
    const desktopToggle = await desktop.getByRole('group', { name: '자막 표시 언어' }).count();
    assert.equal(desktopToggle, 1);

    const isTranslation = request => request.url().endsWith('/captions/translation');
    const changeFailed = recorder.getByText('자막 번역 설정을 바꾸지 못했습니다. 다시 시도해 주세요.');
    for (const outcome of ['refused', 'aborted']) {
      const deadline = await recorder.evaluateHandle(holdTranslationTimeout);
      const incoming = Promise.withResolvers();
      await recorder.route('**/api/meetings/captions/translation', route => incoming.resolve(route), { times: 1 });
      const oldRequest = recorder.waitForRequest(isTranslation);
      await picker.click();
      await recorder.locator('button[data-lang-code="fr"]').click();
      const [request, route] = await Promise.all([oldRequest, incoming.promise]);
      assert.equal(route.request(), request);
      const refusal = await route.fetch();
      const oldRun = request.postDataJSON().run;
      await recorder.getByRole('button', { name: '일시정지' }).click();
      await recorder.locator('[data-caption-panel="paused"]').waitFor();
      mock.enabled = false;
      await recorder.getByRole('button', { name: '다시 녹음' }).click();
      await picker.waitFor();
      assert.equal(await picker.getAttribute('aria-label'), '자막 번역 언어, 꺼짐');
      await picker.click();
      await recorder.locator('button[data-lang-code="en"]').click();
      await recorder.getByRole('button', { name: '자막 번역 언어, 영어', exact: true }).waitFor();
      assert.notEqual(translationCalls.at(-1).run, oldRun);
      if (outcome === 'aborted') {
        const aborted = recorder.waitForEvent('requestfailed', { predicate: failed => failed === request });
        await deadline.evaluate(gate => gate.release());
        assert.equal((await aborted).failure().errorText, 'net::ERR_ABORTED');
        await recorder.waitForFunction(gate => gate.error === 'AbortError', deadline, { timeout: 4000 });
        await route.abort();
      } else {
        const oldResponse = recorder.waitForResponse(response => response.request() === request, { timeout: 4000 });
        await route.fulfill({ response: refusal });
        const delivered = await oldResponse;
        assert.equal(delivered.status(), 503);
        assert.equal((await delivered.json()).block, 'caption-translation-disabled');
      }
      await deadline.dispose();
      await toggle.getByRole('button', { name: '원문' }).click();
      await recorder.locator(caption).getByText(marker + '확정-', { exact: false }).first().waitFor();
      assert.equal(await unavailable.count(), 0);
      assert.equal(await changeFailed.count(), 0);
      assert.equal(await picker.getAttribute('aria-label'), '자막 번역 언어, 영어');
    }

    const denied = await fetch(base + '/api/meetings/session?id=' + encodeURIComponent(sid) + '&part=captions', { headers: { 'X-Synthetic-Identity': 'disallowed@example.com' } });
    assert.equal(denied.status, 401);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ translate: 'passed', translationCalls: translationCalls.length, viewerTranslationCalls: viewerTranslationCalls.length, port }));
  } finally {
    for (const p of pages) {
      try { await p.unrouteAll({ behavior: 'ignoreErrors' }); } catch {}
    }
    if (browser) {
      try { await browser.close(); } catch {}
    }
    if (host.exitCode === null && host.signalCode === null) host.kill('SIGTERM');
    const terminate = setTimeout(() => host.kill('SIGKILL'), 5000);
    const [code, signal] = await exited;
    clearTimeout(terminate);
    console.log('Owned caption test host exited', host.pid, code, signal);
    assert.equal(code, 0);
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });

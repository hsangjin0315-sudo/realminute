const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium, devices, webkit } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const engines = { chromium, webkit };
const chosen = (process.env.REALMINUTE_TYPOGRAPHY_BROWSER || 'chromium').split(',');
const longText = '회의 내용을 확인하고 다음 단계와 담당자를 정리합니다. '.repeat(24);
const title = '합성 회의 제목과 긴 내용을 확인하는 테스트';
const sid = 'example-finished-1';
const shell = '<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>';
const fontName = 'Pretendard Variable';
const fontAsset = /^\/meetings-font-[A-Za-z0-9_-]{8}\.woff2$/;
const probes = {
  list: { size: '13px', weight: '500', lineHeight: '20.15px' },
  prepare: { size: '22px', weight: '600', lineHeight: '34.1px' },
  record: { size: '14px', weight: '400', lineHeight: '21.7px' },
  heading: { size: '16px', weight: '650', lineHeight: '28px' },
  body: { size: '15px', weight: '400', lineHeight: '26.25px' },
  transcript: { size: '13px', weight: '400', lineHeight: '21.125px' },
  memo: { size: '15px', weight: '400', lineHeight: '28px' },
  chat: { size: '13px', weight: '400', lineHeight: '21.125px' },
  edit: { size: '13px', weight: '400', lineHeight: '20.15px' },
};

async function loadedFace(page, family) {
  return page.evaluate(async (family) => {
    const faces = await document.fonts.load(`16px "${family}"`, '한글 회의').catch(() => []);
    return faces.length > 0 && faces.every((face) => face.status === 'loaded');
  }, family);
}

async function typography(locator, expected, label) {
  await locator.waitFor();
  const actual = await locator.evaluate((el) => {
    const css = getComputedStyle(el);
    return { size: css.fontSize, weight: css.fontWeight, lineHeight: css.lineHeight };
  });
  for (const [key, value] of Object.entries(expected)) {
    if (key === 'lineHeight') assert.ok(Math.abs(parseFloat(actual[key]) - parseFloat(value)) < 0.1, `${label} ${key}: ${actual[key]} expected ${value}`);
    else assert.equal(actual[key], value, `${label} ${key}`);
  }
}

async function noHorizontalOverflow(page, label) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  assert.ok(overflow <= 1, `${label} has ${overflow}px horizontal overflow`);
}

const atNarrowWidth = (probe, width, lineHeight) => (width < 500 ? { ...probe, size: '16px', lineHeight } : probe);

async function runReview(browser, engine, width) {
  const mobile = width < 500 ? devices['iPhone 14'] : {};
  const context = await browser.newContext({ ...mobile, viewport: { width, height: 844 }, permissions: engine === 'chromium' ? ['microphone'] : [] });
  try {
    const world = meetingWorld({ finished: [title] });
    Object.assign(world.sessions.get(sid), { review_stage: 'review_pending', transcribe_status: 'completed', minutes_current_version: 1, minutes_versions: [1] });
    world.memos.set(sid, [{ id: 'example-memo', text: longText }]);
    await world.install(context);
    await context.routeWebSocket('**/api/meetings/ws**', (socket) => socket.close());
    const servedFonts = [];
    await context.route('**/*', async (route) => {
      const url = new URL(route.request().url());
      const p = url.pathname;
      if (p === '/') return route.fulfill({ contentType: 'text/html', body: shell });
      if (url.origin === ORIGIN && /\.woff2$/.test(p)) {
        const file = path.resolve(__dirname, '../dist', path.basename(p));
        if (fontAsset.test(p) && fs.existsSync(file)) {
          servedFonts.push(p);
          return route.fulfill({ contentType: 'font/woff2', body: fs.readFileSync(file) });
        }
        return route.abort();
      }
      const json = (data) => route.fulfill({ json: data });
      if (p.endsWith('/audio')) return route.fulfill({ status: 404, json: { ok: false, error: '합성 회의에 녹음 파일이 없습니다.' } });
      if (p.endsWith('/versions')) return json({ ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }] }] } });
      if (p.endsWith('/html')) return json({ ok: true, version: 1, html: `<h1>합성 회의록</h1><h2>합성 안건</h2><p>${longText}</p>` });
      if (p.endsWith('/raw')) return json({ ok: true, version: 1, markdown: `# 합성 회의록\n\n${longText}` });
      if (p.endsWith('/minutes')) return json({ ok: true, version: 1, minutes: `# 합성 회의록\n\n${longText}` });
      if (p.endsWith('/transcript/segments')) return json({ ok: true, segments: [{ speaker: 'spk_1', start_sec: 0, end_sec: 1, text: longText }], count: 1, total: 1, next_offset: null });
      return route.fallback();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    await page.goto(`${ORIGIN}/`);
    await page.getByRole('button', { name: new RegExp(title) }).first().waitFor();
    await page.evaluate(() => {
      const face = new FontFace('Declared Only Example', 'url(/missing-typography.woff2)');
      document.fonts.add(face);
    });
    assert.equal(await loadedFace(page, 'Declared Only Example'), false, 'a declared but unavailable face must not count as loaded');
    const hasFont = await loadedFace(page, fontName);
    assert.equal(hasFont, true, `${fontName} must be a loaded @font-face for Korean text`);
    assert.ok(servedFonts.length > 0, 'Korean font loading must request a real bundled font asset');
    const distinctGlyphs = await page.evaluate((family) => {
      const canvas = document.createElement('canvas');
      const ctx = canvas.getContext('2d');
      ctx.font = '32px monospace';
      const fallback = ctx.measureText('한글 회의록 가나다').width;
      ctx.font = `32px "${family}", monospace`;
      return Math.abs(ctx.measureText('한글 회의록 가나다').width - fallback) > 0.01;
    }, fontName);
    assert.ok(distinctGlyphs, 'Korean glyphs must render differently from the fallback');
    if (engine === 'chromium') {
      const devtools = await context.newCDPSession(page);
      await devtools.send('DOM.enable');
      await devtools.send('CSS.enable');
      const visibleTitle = page.getByText(title, { exact: true }).first();
      await visibleTitle.evaluate(el => el.setAttribute('data-font-probe', ''));
      const { root } = await devtools.send('DOM.getDocument');
      const { nodeId } = await devtools.send('DOM.querySelector', { nodeId: root.nodeId, selector: '[data-font-probe]' });
      const { fonts } = await devtools.send('CSS.getPlatformFontsForNode', { nodeId });
      assert.ok(fonts.some(font => font.isCustomFont && /Pretendard/.test(font.familyName)),
        'the rendered Korean list title uses the bundled font');
      await visibleTitle.evaluate(el => el.removeAttribute('data-font-probe'));
      await devtools.detach();
    }
    await typography(page.getByText(title, { exact: true }).first(), probes.list, 'list title');
    await noHorizontalOverflow(page, 'list');
    if (engine === 'webkit') return;
    await page.getByText(title, { exact: true }).first().click();
    await typography(page.locator('.minutes-doc h2').filter({ hasText: '합성 안건' }), probes.heading, 'minutes heading');
    const paragraph = page.locator('.minutes-doc p').filter({ hasText: '회의 내용을' }).first();
    await typography(paragraph, probes.body, 'minutes body');
    const paragraphLinesFit = await paragraph.evaluate(el => {
      const text = document.createRange();
      text.selectNodeContents(el);
      const lines = [...text.getClientRects()];
      const box = el.getBoundingClientRect();
      return lines.length > 1 && lines.every(line => line.left >= box.left - 1 && line.right <= box.right + 1);
    });
    assert.ok(paragraphLinesFit, 'long Korean minutes wrap within the reading column');
    await noHorizontalOverflow(page, 'finished meeting');
    await page.getByRole('radio', { name: '녹취', exact: true }).first().click();
    await page.getByRole('button', { name: /회의 내용을 확인하고 다음 단계/ }).first().waitFor();
    await typography(page.getByRole('button', { name: /회의 내용을 확인하고 다음 단계/ }).first(), probes.transcript, 'transcript');
    await noHorizontalOverflow(page, 'transcript');
    await page.getByRole('radio', { name: /^메모/ }).first().click();
    await page.getByRole('group', { name: '시간 메모 블록 목록' }).getByRole('textbox').first().waitFor();
    await typography(page.getByRole('group', { name: '시간 메모 블록 목록' }).getByRole('textbox').first(), atNarrowWidth(probes.memo, width, '28px'), 'memo');
    await noHorizontalOverflow(page, 'memo');
    await page.getByRole('radio', { name: '대화', exact: true }).first().click();
    await page.locator('#ws-chat-input-past').waitFor();
    await typography(page.locator('#ws-chat-input-past'), atNarrowWidth(probes.chat, width, '26px'), 'chat');
    await noHorizontalOverflow(page, 'chat');
    if (width < 500) await page.getByRole('radio', { name: '회의록', exact: true }).first().click();
    await page.getByRole('button', { name: '편집', exact: true }).click();
    const source = page.getByRole('textbox', { name: '원문', exact: true });
    await source.waitFor();
    await typography(source, atNarrowWidth(probes.edit, width, '24.8px'), 'editor');
    await source.fill(`# 합성 회의록\n\n${longText}`);
    const scroll = await source.evaluate((el) => ({ content: el.scrollHeight, box: el.clientHeight, page: document.documentElement.scrollHeight, viewport: innerHeight }));
    assert.ok(scroll.content > scroll.box || scroll.page > scroll.viewport, 'long editable minutes remain vertically reachable');
    await noHorizontalOverflow(page, 'minutes edit');
    if (width === 390) {
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      const editorSize = await source.evaluate(el => getComputedStyle(el).fontSize);
      assert.equal(editorSize, '32px', 'editor follows the browser root font size');
      assert.ok(await source.isEditable(), 'minutes remain editable with larger text');
      await noHorizontalOverflow(page, 'minutes edit at 200% font size');
    }
  } finally { await context.close(); }
}

async function runPrepare(browser, engine, width) {
  const mobile = width < 500 ? devices['iPhone 14'] : {};
  const context = await browser.newContext({ ...mobile, viewport: { width, height: 844 }, permissions: engine === 'chromium' ? ['microphone'] : [] });
  try {
    await meetingWorld().install(context);
    await context.route(ORIGIN + '/', (route) => route.fulfill({ contentType: 'text/html', body: shell }));
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    await page.goto(ORIGIN + '/');
    await page.getByRole('button', { name: '새 회의', exact: true }).first().click();
    await page.locator('#note-title:enabled').waitFor();
    await page.getByRole('button', { name: '녹음 시작', exact: true }).waitFor();
    await typography(page.locator('#note-title'), probes.prepare, 'prepare title');
    await typography(page.getByRole('button', { name: '녹음 시작', exact: true }), probes.record, 'record');
    await noHorizontalOverflow(page, 'prepare');
    if (engine === 'chromium' && width === 390) {
      await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
      await page.getByRole('region', { name: '선택한 회의 노트' }).getByText('녹음 중', { exact: true }).first().waitFor();
      await noHorizontalOverflow(page, 'recording');
    }
  } finally {
    await context.close();
  }
}

(async () => {
  for (const engine of chosen) {
    assert.ok(engines[engine], `unknown browser ${engine}`);
    const launch = engine === 'chromium'
      ? { args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] }
      : { executablePath: process.env.REALMINUTE_WEBKIT_EXECUTABLE };
    const browser = await engines[engine].launch(launch);
    try {
      for (const width of [320, 390, 1280]) {
        await runReview(browser, engine, width);
        await runPrepare(browser, engine, width);
        console.log(`PASS typography ${engine} ${width}`);
      }
    } finally {
      await browser.close();
    }
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const ROOT = path.resolve(__dirname, '../../..');
const SHELL_META = execFileSync('python3', ['-c', [
  'import re',
  'from realminute import teamserver',
  'h = object.__new__(teamserver.TeamHandler)',
  'h.settings = {"admin_groups": [], "secret": "synthetic", "mode": "no-login"}',
  'h._meet_developer = lambda: False',
  'h._meet_may_back_up = lambda: False',
  'h._csrf = lambda uid: ""',
  'h._is_local = lambda: False',
  'page = h._page({"email": "owner@example.com", "id": "owner@example.com"})',
  'print(re.search(r"<meta name=\\"viewport\\"[^>]*>", page).group(0))',
].join('\n')], {
  cwd: ROOT, env: { ...process.env, PYTHONPATH: 'server/src' }, encoding: 'utf8',
}).trim();

const SHELL_HTML = `<!doctype html><html lang="ko"><head><meta charset="utf-8">${SHELL_META}`
  + '<link rel="stylesheet" href="/meetings-app.css"></head><body>'
  + '<div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div>'
  + '<script type="module" src="/meetings-app.js"></script></body></html>';

async function rect(page, selector) {
  return page.evaluate((sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { top: r.top, bottom: r.bottom, left: r.left, right: r.right, height: r.height };
  }, selector);
}

async function pullToOverscroll(page) {
  await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight + 600));
  await page.mouse.move(195, 300);
  await page.mouse.wheel(0, 1200);
  await page.waitForTimeout(250);
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 3,
      permissions: ['microphone'],
    });
    const world = meetingWorld();
    await world.install(context);
    await context.route('**/*', (route) => {
      if (new URL(route.request().url()).pathname === '/') return route.fulfill({ contentType: 'text/html', body: SHELL_HTML });
      return route.fallback();
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`${ORIGIN}/`);

    const viewport = await page.locator('meta[name="viewport"]').getAttribute('content');
    assert.match(viewport, /maximum-scale=1(\.0)?/, `viewport blocks pinch zoom: ${viewport}`);
    assert.match(viewport, /user-scalable=no/, `viewport blocks user scaling: ${viewport}`);

    const small = await page.evaluate(() => {
      const input = document.createElement('input');
      input.setAttribute('aria-label', '작은 글자 입력');
      input.style.cssText = 'position:fixed;top:100px;left:10px;font-size:12px;width:100px;height:30px;z-index:9999';
      document.body.append(input);
      input.focus();
      return { scale: window.visualViewport?.scale ?? 1 };
    });
    await page.waitForTimeout(300);
    const focusedScale = await page.evaluate(() => window.visualViewport?.scale ?? 1);
    assert.equal(focusedScale, 1, `focusing a small input keeps scale at 1 (initial ${small.scale})`);
    await page.evaluate(() => document.querySelector('[aria-label="작은 글자 입력"]')?.remove());

    const htmlOverscroll = await page.evaluate(() => getComputedStyle(document.documentElement).overscrollBehaviorY);
    assert.equal(htmlOverscroll, 'none', `root overscroll is disabled (${htmlOverscroll})`);

    await page.getByRole('button', { name: '새 회의', exact: true }).click();
    const dock = page.getByRole('region', { name: '녹음·올리기·진행 상태' });
    await dock.waitFor({ timeout: 10000 });
    await page.locator('[data-memo-scope="past"] textarea').first()
      .fill(Array.from({ length: 50 }, (_, i) => `합성 메모 줄 ${i} 화면을 길게 만듭니다`).join('\n'));
    assert.ok(await page.evaluate(() => document.documentElement.scrollHeight > window.innerHeight + 400),
      'the note is long enough to scroll');

    const anchors = ['header.sticky', '[data-note-toolbar]', '[role="region"][aria-label="녹음·올리기·진행 상태"]'];
    const before = await Promise.all(anchors.map((selector) => rect(page, selector)));
    assert.ok(before.every(Boolean), 'header, top dock and recorder dock are present');
    await pullToOverscroll(page);
    assert.ok(await page.evaluate(() => window.scrollY > 200), 'scrolled to the end of the note');
    const after = await Promise.all(anchors.map((selector) => rect(page, selector)));
    for (let i = 0; i < anchors.length; i += 1) {
      assert.ok(after[i] && Math.abs(after[i].top - before[i].top) <= 1
        && Math.abs(after[i].bottom - before[i].bottom) <= 1,
      `${anchors[i]} stays anchored after overscroll (${before[i].top}/${before[i].bottom} -> ${after[i]?.top}/${after[i]?.bottom})`);
    }
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    assert.ok(overflow <= 0, `no horizontal overflow (${overflow}px)`);

    const toolbar = page.locator('[data-note-toolbar]');
    const toolbarBox = await toolbar.boundingBox();
    assert.ok(toolbarBox && toolbarBox.width <= 391, `top dock fits the viewport (${toolbarBox?.width}px)`);
    await toolbar.getByRole('button', { name: '제목 추천', exact: true }).click();
    const suggestion = page.locator('[role="dialog"][aria-label="제목 추천"], [data-radix-popper-content-wrapper] [aria-label="제목 추천"]');
    await suggestion.first().waitFor({ timeout: 5000 });
    const suggestionBox = await suggestion.first().boundingBox();
    assert.ok(suggestionBox && suggestionBox.x >= 0 && suggestionBox.x + suggestionBox.width <= 391
      && suggestionBox.y >= 0 && suggestionBox.y + suggestionBox.height <= 845,
    `top dock popover stays in viewport (${JSON.stringify(suggestionBox)})`);
    await page.keyboard.press('Escape');

    const accountButton = page.getByRole('button', { name: '계정 메뉴' });
    await accountButton.click();
    const menu = page.getByRole('menu');
    await menu.waitFor({ timeout: 5000 });
    const menuBox = await menu.boundingBox();
    assert.ok(menuBox && menuBox.x >= 0 && menuBox.x + menuBox.width <= 391
      && menuBox.y >= 0 && menuBox.y + menuBox.height <= 845, `account popover stays in viewport (${JSON.stringify(menuBox)})`);
    await page.keyboard.press('Escape');

    assert.deepEqual(errors, []);
    await context.close();
    console.log('PASS mobile viewport zoom, dock anchoring and popover at 390x844');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });

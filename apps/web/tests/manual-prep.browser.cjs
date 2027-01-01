const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const path = require('node:path');
const { createInterface } = require('node:readline');
const { chromium } = require('playwright');

const repo = path.resolve(__dirname, '../../..');
const ALICE = 'alice@example.com';
const BOB = 'bob@example.com';
const PRIVATE_TITLE = '예시 주간 점검';
const PRIVATE_PERSON = '예시 가람 담당';

async function waitForTitle(page, title) {
  await page.waitForFunction(expected => {
    const input = document.querySelector('#note-title');
    return input && input.value === expected;
  }, title);
}

async function checkManualPrep(browser, origin, sid) {
  const context = await browser.newContext({
    baseURL: origin, viewport: { width: 1280, height: 900 },
    extraHTTPHeaders: { 'X-Synthetic-Account': ALICE },
  });
  context.setDefaultTimeout(10_000);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const sessionReplies = [];
  page.on('response', async response => {
    if (response.url().includes('/api/meetings/sessions?')) {
      sessionReplies.push(await response.json().catch(() => null));
    }
  });

  await page.goto('/#past-' + encodeURIComponent(sid));
  await page.locator('#note-title:enabled').waitFor();
  const titleInput = page.locator('#note-title');
  const participants = page.locator('#note-participants');
  const suggestTitle = page.getByRole('button', { name: '제목 추천', exact: true });
  const pickerButton = page.getByRole('button', { name: '참석자 선택', exact: true });

  await suggestTitle.click();
  const titlePopover = page.getByRole('dialog', { name: '제목 추천' });
  await titlePopover.waitFor();
  const titleRows = titlePopover.locator('button');
  await titleRows.first().waitFor();
  assert.deepEqual((await titleRows.allInnerTexts()).map(text => text.replace(/\s+/gu, ' ').trim()), [
    '예시 주간 점검 2회 · 2026-12-20',
    '예시 사업 협의 1회 · 2026-12-25',
    '예시 점검 협의 1회 · 2026-12-24',
  ]);
  await titlePopover.getByRole('button', { name: /예시 사업 협의/ }).click();
  await waitForTitle(page, '예시 사업 협의');
  const savedTitle = await (await context.request.get('/api/meetings/session?id=' + encodeURIComponent(sid))).json();
  assert.equal(savedTitle.session.title, '예시 사업 협의', 'chosen title is saved on the server');

  await pickerButton.click();
  const picker = page.getByRole('dialog', { name: '참석자 선택' });
  await picker.waitFor();
  await picker.getByRole('button', { name: '추천', exact: true }).click();
  await picker.getByText('예시 보람').first().waitFor();
  const recommended = (await picker.locator('.attendee-check').allInnerTexts()).map(text => text.replace(/\s+/gu, ' ').trim());
  assert.equal(recommended[0], '예시 보람2회 · 2026-12-25 · 회의명 일치');
  assert.equal(recommended[1], '예시 가람 담당3회 · 2026-12-24 · 회의명 일치');
  assert.ok(recommended[1].includes(PRIVATE_PERSON));
  await picker.locator('.attendee-check').filter({ hasText: '예시 나래' }).locator('input[type=checkbox]').check();
  await picker.getByRole('button', { name: '명단 적용', exact: true }).click();
  await page.waitForFunction(() => (document.querySelector('#note-participants')?.value || '').includes('예시 나래'));
  const afterSuggest = await (await context.request.get('/api/meetings/inputs?part=info&session_id=' + encodeURIComponent(sid))).json();
  assert.match(afterSuggest.info.participants.value.text, /예시기관: 예시 나래/);

  await pickerButton.click();
  await picker.getByRole('button', { name: '최근 조합', exact: true }).click();
  await picker.locator('.attendee-recent-row').first().waitFor();
  await picker.locator('.attendee-recent-row').first().click();
  await picker.getByRole('button', { name: '명단 적용', exact: true }).click();
  await page.waitForFunction(expected => (document.querySelector('#note-participants')?.value || '').includes(expected), '예시 보람');
  await pickerButton.click();
  await picker.getByRole('button', { name: '최근 조합', exact: true }).click();
  await picker.locator('.attendee-recent-row').nth(1).click();
  await picker.getByRole('button', { name: '명단 적용', exact: true }).click();
  await page.waitForFunction(expected => (document.querySelector('#note-participants')?.value || '').includes(expected), PRIVATE_PERSON);

  await pickerButton.click();
  await picker.getByRole('textbox', { name: '소속', exact: true }).fill('협력 기관');
  await picker.getByRole('textbox', { name: '이름', exact: true }).fill('외부 한명');
  await picker.getByRole('button', { name: '외부 참석자 추가', exact: true }).click();
  await picker.getByRole('button', { name: '명단 적용', exact: true }).click();
  await page.waitForFunction(() => (document.querySelector('#note-participants')?.value || '').includes('협력 기관: 외부 한명'));

  let failOnce = true;
  await page.route('**/api/meetings/sessions?*', async route => {
    if (failOnce) {
      failOnce = false;
      await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ ok: false, error: '잠시 뒤 다시 시도해 주세요.' }) });
    } else {
      await route.continue();
    }
  });
  await suggestTitle.click();
  await titlePopover.getByText(/추천을 불러오지 못했습니다/).waitFor();
  await titlePopover.getByRole('button', { name: '다시 불러오기', exact: true }).click();
  await titlePopover.getByRole('button', { name: /예시 점검 협의/ }).waitFor();
  await titlePopover.getByRole('button', { name: '닫기', exact: true }).click().catch(() => page.keyboard.press('Escape'));
  await page.unroute('**/api/meetings/sessions?*');

  const aliceReply = sessionReplies.find(reply => reply && Array.isArray(reply.sessions) && reply.sessions.length > 0);
  assert.ok(aliceReply, 'account A received its own sessions from the server');
  assert.ok(aliceReply.sessions.some(row => row.title === PRIVATE_TITLE));
  await context.setExtraHTTPHeaders({ 'X-Synthetic-Account': BOB });
  const bobReply = await (await context.request.get('/api/meetings/sessions?limit=200&sort=date_desc')).json();
  assert.equal(bobReply.sessions.length, 0, 'server returns 0 sessions for account B');
  const bobPrepared = await (await context.request.post('/api/meetings/start', {
    headers: { 'X-Requested-With': 'XMLHttpRequest' }, data: { prepare: true },
  })).json();
  assert.ok(bobPrepared.session_id, 'account B can prepare its own meeting');
  await page.goto('/#past-' + encodeURIComponent(bobPrepared.session_id));
  await page.reload();
  await page.locator('#note-title:enabled').waitFor();
  assert.equal((await page.locator('body').innerText()).includes(PRIVATE_TITLE), false, 'account A title is not on screen');
  await suggestTitle.click();
  await titlePopover.getByText('추천할 제목이 없습니다. 회의명을 직접 입력해 주세요.').waitFor();
  assert.equal(await titlePopover.getByText(PRIVATE_TITLE).count(), 0);
  await page.keyboard.press('Escape');
  await pickerButton.click();
  await picker.getByRole('button', { name: '추천', exact: true }).click();
  await picker.getByText('추천할 참석자가 없습니다. 참석자 칸에 직접 입력하거나 외부 참석자를 추가해 주세요.').waitFor();
  await picker.getByRole('button', { name: '최근 조합', exact: true }).click();
  await picker.getByText('불러올 최근 조합이 없습니다.').waitFor();
  await picker.getByRole('button', { name: '취소', exact: true }).click();
  const stored = await page.evaluate(() => ({
    local: Object.entries(localStorage),
    session: Object.entries(sessionStorage),
  }));
  const sharedStorage = JSON.stringify(stored);
  assert.equal(sharedStorage.includes(PRIVATE_TITLE), false, 'no prior account title in shared browser storage');
  assert.equal(sharedStorage.includes(PRIVATE_PERSON), false, 'no prior account attendee in shared browser storage');

  await page.route('**/api/meetings/sessions?*', async route => {
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(aliceReply) });
  });
  await suggestTitle.click();
  await titlePopover.getByText(PRIVATE_TITLE).waitFor();
  console.log('COUNTEREXAMPLE confirmed: leaked server response exposes the prior account title');
  await page.unroute('**/api/meetings/sessions?*');
  await page.reload();
  await page.locator('#note-title:enabled').waitFor();
  await suggestTitle.click();
  await titlePopover.getByText('추천할 제목이 없습니다. 회의명을 직접 입력해 주세요.').waitFor();

  assert.deepEqual(errors, []);
  console.log('PASS manual-prep: title/attendee recommendations, recent list bulk load, direct entry, empty and retry states, account isolation');
  await context.close();
}

async function main() {
  const directory = mkdtempSync(path.join(tmpdir(), 'minutes-manual-prep-'));
  const host = spawn('python3', [path.join(repo, 'server/tests/manual_prep_browser_host.py'), directory], {
    env: { PATH: process.env.PATH, HOME: directory, XDG_DATA_HOME: directory, TMPDIR: directory,
      PYTHONPATH: path.join(repo, 'server/src') + ':' + path.join(repo, 'server/tests'),
      PYTHONDONTWRITEBYTECODE: '1', MINUTES_PRETRANSCRIBE: '0', LANG: 'C.UTF-8' },
    stdio: ['pipe', 'pipe', 'ignore'],
  });
  const lines = createInterface({ input: host.stdout });
  const exited = once(host, 'close');
  let browser;
  try {
    const [line] = await Promise.race([
      once(lines, 'line', { signal: AbortSignal.timeout(15_000) }),
      exited.then(([code]) => { throw new Error('Manual prep host exited before startup: ' + code); }),
    ]);
    const { port, sid } = JSON.parse(line);
    console.log('Owned manual-prep host PID', host.pid, 'port', port);
    browser = await chromium.launch();
    await checkManualPrep(browser, 'http://127.0.0.1:' + port, sid);
  } finally {
    try {
      await browser?.close();
    } finally {
      host.stdin.end();
      const deadline = setTimeout(() => host.kill('SIGKILL'), 5000);
      try {
        const [code, signal] = await exited;
        console.log('Owned manual-prep host PID', host.pid, 'exit', code, 'signal', signal);
        assert.equal(code, 0, 'Manual prep host must exit cleanly');
      } finally {
        clearTimeout(deadline);
        lines.close();
        rmSync(directory, { recursive: true, force: true });
      }
    }
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });

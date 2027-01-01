const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const title = 'Example question history';
const first = '예제 회의의 다음 검토 일정을 어느 날로 정할까요?';
const second = 'ExampleIdentifier'.repeat(20);
const legacy = '1. 예제 일정 확인\n2. Example follow-up';

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext({ viewport: { width: 320, height: 850 } });
    const world = meetingWorld({ finished: [title] });
    const session = world.sessions.values().next().value;
    Object.assign(session, { review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1] });
    await world.install(context);
    await context.route('**/api/meetings/chat?**', (route) => route.fulfill({
      json: { ok: true, messages: [
        { id: 'example-old', kind: 'question', role: 'agent', text: legacy },
        { id: 'example-current', kind: 'question', role: 'agent', text: '확인할 내용이 있습니다.', questions: [
          { id: 'q1', question: first },
          { id: 'q2', question: second },
        ] },
      ] },
    }));
    const page = await context.newPage();
    await page.goto(ORIGIN);
    await page.getByRole('button', { name: new RegExp(title) }).click();
    await page.getByRole('radio', { name: '대화', exact: true }).first().click();
    const firstItem = page.getByRole('listitem').filter({ hasText: first }).last();
    await firstItem.waitFor({ timeout: 6000 });
    assert.equal(await firstItem.textContent(), first);
    assert.equal(await firstItem.evaluate((el) => getComputedStyle(el.parentElement).listStyleType), 'decimal');
    assert.equal(await firstItem.locator('xpath=following-sibling::li').textContent(), second);
    const old = page.getByText(legacy);
    assert.equal(await old.textContent(), legacy);
    assert.equal(await old.evaluate((el) => getComputedStyle(el).whiteSpace), 'pre-wrap');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), 0);
    console.log('PASS historical questions retain their order, lines and narrow-screen bounds');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

const assert = require('node:assert/strict');
const { chromium, devices } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const touch = await browser.newContext(devices['iPhone 13']);
    const keyboard = await browser.newContext();
    for (const context of [touch, keyboard]) await meetingWorld().install(context);

    const phone = await touch.newPage();
    await phone.goto(ORIGIN);
    const phoneTrigger = phone.getByRole('button', { name: /^필터/ });
    const top = await phone.evaluate(() => scrollY);
    await phoneTrigger.tap();
    const filter = phone.getByRole('dialog', { name: '필터', exact: true });
    const kind = filter.getByRole('combobox', { name: '구분' });
    await filter.locator('h2:focus').waitFor({ timeout: 5000 });
    assert.equal(await phone.evaluate(() => scrollY), top);
    await kind.selectOption('project');
    assert.equal(await kind.inputValue(), 'project');
    await filter.getByRole('button', { name: '필터 초기화', exact: true }).tap();
    assert.equal(await kind.inputValue(), 'all');

    const desktop = await keyboard.newPage();
    await desktop.goto(ORIGIN);
    const desktopTrigger = desktop.getByRole('button', { name: '필터', exact: true });
    await desktopTrigger.press('Enter');
    await desktop.locator('#mtg-kind-filter:focus').waitFor();
    await desktop.keyboard.press('Escape');
    await desktop.getByRole('dialog', { name: '필터', exact: true }).waitFor({ state: 'hidden' });
    await desktop.waitForFunction((element) => element === document.activeElement, await desktopTrigger.elementHandle(), { timeout: 5000 })
      .catch((error) => { throw new Error('closing the filter returns keyboard focus to its trigger', { cause: error }); });
    console.log('PASS filter opens without focusing a picker on touch and returns keyboard focus');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

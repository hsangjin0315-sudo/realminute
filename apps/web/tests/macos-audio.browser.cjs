const assert = require('node:assert/strict');
const { test } = require('node:test');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

for (const supported of [false, true]) {
  test(supported ? 'Mac audio denial shows recovery in the dock and input menu' : 'older Mac offers microphone recording', async t => {
    const browser = await chromium.launch({ args: ['--mute-audio'] });
    t.after(() => browser.close());
    const context = await browser.newContext();
    await meetingWorld().install(context);
    const page = await context.newPage();
    await page.addInitScript(supported => {
      window.realminuteDesktop = { systemAudio: { mac: true, supported } };
      navigator.mediaDevices.enumerateDevices = async () => [];
      navigator.mediaDevices.getDisplayMedia = async () => new MediaStream();
      navigator.mediaDevices.getUserMedia = async () => {
        window.micOpened = true;
        return new AudioContext().createMediaStreamDestination().stream;
      };
    }, supported);
    await page.goto(ORIGIN);
    const inputs = page.locator('[data-mic-trigger]');
    const system = page.getByRole('radio', { name: /시스템 소리/ });
    await inputs.click();
    if (supported) {
      await system.click();
      await page.locator('[data-record-start]').click();
      await page.getByText(/시스템 설정.*마이크/).waitFor({ timeout: 3000 });
      await inputs.click();
      assert.match(await page.getByRole('radiogroup').locator('..').innerText(), /시스템 설정.*마이크/);
    } else {
      assert.ok(await system.isDisabled());
      assert.match(await system.innerText(), /macOS 14\.2.*마이크/);
    }
    assert.equal(await page.evaluate(() => !!window.micOpened), false);
    await page.getByRole('radio', { name: '기본 마이크' }).click();
    await page.locator('[data-record-start]').click();
    await page.waitForFunction(() => window.realminuteCloseState() === 'recording');
    assert.equal(await page.evaluate(() => window.micOpened), true);
  });
}

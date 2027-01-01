const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-overlay-focus-864-'));
  const entry = path.join(owned, 'entry.tsx');
  const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
  fs.writeFileSync(entry, `import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ExportPopover } from '../../src/features/workspace/ExportPopover.tsx';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import { Popover, PopoverContent, PopoverTrigger } from '../../src/ui/overlay.tsx';
import { Segmented } from '../../src/ui/segmented.tsx';
import '../../src/app.css';
wsStore().set({ sid: 'synthetic-overlay-meeting', currentVersion: 1 });
function Choices({ label }) {
  const [value, setValue] = useState('first');
  return <Segmented label={label} value={value} onChange={setValue} options={[
    { value: 'first', label: 'First' }, { value: 'hidden', label: 'Hidden', hidden: true },
    { value: 'second', label: 'Second' }, { value: 'last', label: 'Last' },
  ]} />;
}
createRoot(document.getElementById('app')).render(<>
  <ExportPopover />
  <Choices label="Synthetic choices" />
  <Choices label="Independent choices" />
  <Popover>
    <PopoverTrigger>Synthetic popover</PopoverTrigger>
    <PopoverContent aria-label="Synthetic popover content" onCloseAutoFocus={(event) => {
      window.overlayFocus864.customCloses++;
      event.preventDefault();
    }}><button type="button">Synthetic content action</button></PopoverContent>
  </Popover>
</>);`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage();
    await page.addInitScript(() => {
      const state = { hold: false, timers: new Map(), customCloses: 0 };
      window.overlayFocus864 = state;
      let nextTimer = 0;
      const schedule = window.setTimeout.bind(window);
      const cancel = window.clearTimeout.bind(window);
      window.setTimeout = (fn, delay, ...args) => {
        if (!state.hold || typeof fn !== 'function' || (delay ?? 0) !== 0) return schedule(fn, delay, ...args);
        const id = --nextTimer;
        state.timers.set(id, () => fn(...args));
        return id;
      };
      window.clearTimeout = (id) => {
        state.timers.delete(id);
        cancel(id);
      };
      state.drain = () => {
        state.hold = false;
        const timers = [...state.timers.values()];
        state.timers.clear();
        for (const run of timers) run();
      };
    });
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    let transcript = false;
    await page.route('**/api/meetings/**', async (route) => {
      if (new URL(route.request().url()).pathname.endsWith('/transcript/segments')) {
        return route.fulfill({ json: {
          ok: true, segments: transcript ? [{ text: 'Synthetic transcript', start_sec: 0, end_sec: 1 }] : [], next_offset: null,
        } });
      }
      return route.fulfill({ json: { ok: true } });
    });
    await page.route(`${base}/overlay-focus`, async (route) => route.fulfill({
      contentType: 'text/html',
      body: await server.transformIndexHtml('/overlay-focus', `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`),
    }));
    await page.goto(`${base}/overlay-focus`);
    const trigger = page.getByRole('button', { name: '내보내기', exact: true });
    const exporting = page.getByRole('dialog', { name: '내보내기', exact: true });
    async function close() {
      await exporting.getByRole('combobox', { name: 'HWPX 서식', exact: true }).focus();
      await page.keyboard.press('Escape');
      await exporting.waitFor({ state: 'hidden' });
      assert.equal(await trigger.evaluate((el) => document.activeElement === el), true);
    }
    async function drain() {
      await page.evaluate(() => window.overlayFocus864.drain());
      await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal(await page.evaluate(() => window.overlayFocus864.timers.size), 0);
    }
    await trigger.click();
    await exporting.getByText('전체 녹취가 없어 내려받을 수 없습니다.', { exact: true }).first().waitFor();
    await exporting.getByText('녹취 (TXT) · 자막 (SRT)', { exact: true }).waitFor();
    assert.equal(await exporting.getByRole('link', { name: /녹취 \(TXT\)|자막 \(SRT\)/ }).count(), 0);
    await close();

    transcript = true;
    for (const label of ['Synthetic choices', 'Independent choices']) {
      await trigger.click();
      await page.getByRole('link', { name: '녹취 (TXT)', exact: true }).waitFor();
      await close();
      const group = page.getByRole('radiogroup', { name: label, exact: true });
      const radios = group.getByRole('radio');
      assert.equal(await radios.count(), 3);
      await radios.nth(0).focus();
      await page.keyboard.press('ArrowRight');
      await group.locator('[role="radio"][aria-checked="true"]:focus').filter({ hasText: 'Second' }).waitFor();
      await drain();
      assert.equal(await radios.nth(1).evaluate((el) => document.activeElement === el), true);
      assert.equal(await radios.nth(1).getAttribute('aria-checked'), 'true');
      for (const [key, selected] of [['ArrowDown', 2], ['ArrowRight', 0], ['ArrowLeft', 2], ['ArrowUp', 1], ['Home', 0], ['End', 2]]) {
        await page.keyboard.press(key);
        await page.waitForFunction(({ label, selected }) => {
          const radios = document.querySelector(`[aria-label="${label}"]`).querySelectorAll('[role="radio"]');
          return radios[selected].getAttribute('aria-checked') === 'true' && document.activeElement === radios[selected];
        }, { label, selected });
        assert.deepEqual(await radios.evaluateAll((nodes) => nodes.map((node) => node.tabIndex)),
          [0, 1, 2].map((index) => index === selected ? 0 : -1));
        assert.equal(await group.locator('[aria-checked="true"]').count(), 1);
      }
      const otherLabel = label === 'Synthetic choices' ? 'Independent choices' : 'Synthetic choices';
      const other = page.getByRole('radiogroup', { name: otherLabel, exact: true }).getByRole('radio');
      assert.equal(await other.nth(label === 'Synthetic choices' ? 0 : 2).getAttribute('aria-checked'), 'true');
    }

    const customTrigger = page.getByRole('button', { name: 'Synthetic popover', exact: true });
    await customTrigger.click();
    const custom = page.getByRole('dialog', { name: 'Synthetic popover content', exact: true });
    await custom.waitFor();
    await custom.getByRole('button', { name: 'Synthetic content action', exact: true }).focus();
    await page.evaluate(() => { window.overlayFocus864.hold = true; });
    await page.keyboard.press('Escape');
    await custom.waitFor({ state: 'detached' });
    await page.waitForFunction(() => window.overlayFocus864.timers.size > 0);
    await drain();
    assert.equal(await page.evaluate(() => window.overlayFocus864.customCloses), 1);
    assert.equal(await page.evaluate(() => document.activeElement === document.body), true);
    assert.deepEqual(errors, []);
    console.log('PASS: delayed popover closure preserves moved radio focus, default trigger restoration and caller cancellation');
  } finally {
    if (browser) await browser.close();
    await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

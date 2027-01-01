const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const cases = [
  { name: 'Synthetic recording', options: { keepLabel: '녹음만 보관', discardLabel: '삭제' }, labels: ['회의록 만들기', '녹음만 보관', '삭제'] },
  { name: 'Synthetic upload', options: { upload: true, keepLabel: '나중에 만들기', discardLabel: '선택 취소' }, labels: ['회의록 만들기', '나중에 만들기', '선택 취소'] },
  { name: 'Synthetic custom recording', options: { keepLabel: '합성 녹음 보관', discardLabel: '합성 녹음 지우기' }, labels: ['회의록 만들기', '합성 녹음 보관', '합성 녹음 지우기'] },
  { name: 'Synthetic custom upload', options: { upload: true, keepLabel: '합성 파일 보관', discardLabel: '합성 파일 선택 해제' }, labels: ['회의록 만들기', '합성 파일 보관', '합성 파일 선택 해제'] },
  { name: 'Synthetic recording defaults', options: {}, labels: ['회의록 만들기', '녹음만 보관', '삭제'] },
  { name: 'Synthetic upload defaults', options: { upload: true }, labels: ['회의록 만들기', '나중에 만들기', '선택 취소'] },
  { name: 'Synthetic dialog defaults', options: { dialog: true }, discard: false, labels: ['그래도 만들기', '돌아가기'] },
  { name: 'Synthetic custom dialog', options: { dialog: true, keepLabel: '합성 화면으로 돌아가기' }, discard: false, labels: ['그래도 만들기', '합성 화면으로 돌아가기'] },
];

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-short-recording-actions-929-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    fs.writeFileSync(entry, `import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ShortRecordingActions } from '../../src/features/new/ShortRecordingActions.tsx';
function Actions({ name, options, discard = true }) {
  const [choices, setChoices] = useState([]);
  const choose = (choice) => setChoices((current) => [...current, choice]);
  return <div role="group" aria-label={name}>
    <ShortRecordingActions {...options} onMake={() => choose('make')} onKeep={() => choose('keep')}
      onDiscard={discard ? () => choose('discard') : undefined} />
    <output>{choices.join(',')}</output>
  </div>;
}
const cases = ${JSON.stringify(cases)};
createRoot(document.getElementById('app')).render(<>{cases.map(({ name, options, discard }) =>
  <Actions key={name} name={name} options={options} discard={discard} />)}</>);`);
    const { createServer } = await import('vite');
    server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.route(`${base}/short-recording-actions`, async (route) => route.fulfill({
      contentType: 'text/html',
      body: await server.transformIndexHtml('/short-recording-actions', `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`),
    }));
    await page.goto(`${base}/short-recording-actions`);
    for (const { name, discard, labels } of cases) {
      const group = page.getByRole('group', { name, exact: true });
      await group.getByRole('button', { name: labels[1], exact: true }).waitFor();
      assert.deepEqual((await group.getByRole('button').allTextContents()).map((label) => label.trim()), labels);
      const buttons = group.getByRole('button');
      assert.equal(await buttons.nth(0).getAttribute('data-short-make'), 'true');
      const variants = ['bg-inverse', 'border-line-strong', 'text-danger'];
      for (let i = 0; i < labels.length; i++) {
        assert.ok((await buttons.nth(i).getAttribute('class')).split(/\s+/).includes(variants[i]));
        await group.getByRole('button', { name: labels[i], exact: true }).click();
      }
      await group.locator('output').filter({ hasText: discard === false ? /^make,keep$/ : /^make,keep,discard$/ }).waitFor();
    }
    assert.deepEqual(errors, []);
    console.log('PASS short recording actions: configured labels, defaults, variants and callbacks');
  } finally {
    try { if (browser) await browser.close(); }
    finally {
      try { if (server) await server.close(); }
      finally { fs.rmSync(owned, { recursive: true, force: true }); }
    }
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

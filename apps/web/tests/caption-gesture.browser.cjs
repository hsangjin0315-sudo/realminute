const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { chromium } = require('playwright');

(async () => {
  const repo = path.resolve(__dirname, '../../..');
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'caption-gesture-'));
  const entry = path.join(temporary, 'probe.js');
  const source = path.join(repo, 'apps/web/src/lib/caption-input.ts');
  fs.writeFileSync(entry, `import { createCaptionInput } from ${JSON.stringify(source)};
const { sid } = await fetch('/new', { method: 'POST' }).then(r => r.json());
const events = [];
let tapped = false;
window.addEventListener('pointerdown', () => { tapped = true; }, true);
const realResume = AudioContext.prototype.resume;
AudioContext.prototype.resume = function () {
  return tapped ? realResume.call(this) : new Promise(() => {});
};
window.AudioContext = new Proxy(window.AudioContext, { construct(target, args) {
  const context = Reflect.construct(target, args); void context.suspend(); return context;
} });
const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
const captions = createCaptionInput({ enabled: true, onChange: event => {
  events.push(event.kind === 'running' ? 'running' : event.reason);
} });
Object.assign(window, {
  ready: true,
  events: () => [...events],
  close: () => { captions.close(); stream.getTracks().forEach(t => t.stop()); },
});
captions.update({ kind: 'recording', stream, sid });`);
  let child, browser;
  let stderr = '';
  try {
    const { build } = await import('vite');
    await build({ configFile: false, logLevel: 'error', build: {
      outDir: path.join(temporary, 'built'), emptyOutDir: true, target: 'es2022',
      lib: { entry, formats: ['es'], fileName: () => 'probe.js' },
    } });
    fs.copyFileSync(path.join(repo, 'apps/web/dist/caption-processor.js'), path.join(temporary, 'built/caption-processor.js'));
    child = spawn('python3', [path.join(repo, 'server/tests/caption_input_browser_host.py'), path.join(temporary, 'built')], {
      cwd: repo, env: { ...process.env, PYTHONPATH: path.join(repo, 'server/src'), PYTHONDONTWRITEBYTECODE: '1' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    child.stderr.on('data', chunk => { stderr += chunk; });
    const port = await new Promise((resolve, reject) => {
      let output = '';
      const timer = setTimeout(() => reject(new Error('owned HTTP host did not start: ' + stderr)), 12000);
      child.stdout.on('data', chunk => {
        output += chunk;
        if (output.includes('\n')) { clearTimeout(timer); resolve(JSON.parse(output.split('\n')[0]).port); }
      });
      child.once('exit', code => { clearTimeout(timer); reject(new Error('host exit ' + code + ': ' + stderr)); });
    });
    const base = 'http://127.0.0.1:' + port;
    const state = () => fetch(base + '/state').then(r => r.json());
    browser = await chromium.launch({ headless: true, args: [
      '--no-sandbox', '--disable-audio-output',
      '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
    ] });
    const context = await browser.newContext({ permissions: ['microphone'] });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto(base);
    await page.waitForFunction(() => window.ready);
    await page.waitForFunction(() => window.events().includes('gesture'), null, { timeout: 4000 });
    assert.equal((await state()).opens, 0, 'a suspended audio context opens no caption run');
    await page.mouse.click(5, 5);
    await page.waitForFunction(() => window.events().includes('running'), null, { timeout: 4000 });
    const deadline = Date.now() + 6000;
    let latest = await state();
    while (!latest.runs.some(r => r.frames >= 2) && Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 100));
      latest = await state();
    }
    assert.ok(latest.runs.some(r => r.frames >= 2), 'the first tap starts PCM frames: ' + JSON.stringify(latest.runs));
    await page.evaluate(() => window.close());
    assert.deepEqual(errors, []);
    console.log('PASS: suspended audio context reports a tap request and starts on the first gesture', JSON.stringify(await page.evaluate(() => window.events())));
  } finally {
    if (browser) await browser.close();
    if (child && child.exitCode === null && child.signalCode === null) {
      const exited = new Promise(resolve => child.once('exit', resolve));
      child.kill('SIGTERM');
      await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 4000))]);
      if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await exited; process.exitCode = 1; }
    }
    if (child && child.exitCode !== 0) process.exitCode = 1;
    fs.rmSync(temporary, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

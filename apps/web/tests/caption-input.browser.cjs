const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { chromium } = require('playwright');

(async () => {
  const repo = path.resolve(__dirname, '../../..');
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'caption-native-'));
  const entry = path.join(temporary, 'probe.js');
  const source = path.join(repo, 'apps/web/src/lib/caption-input.ts');
  fs.writeFileSync(entry, `import { createCaptionInput } from ${JSON.stringify(source)};
const { sid } = await fetch('/new', { method: 'POST' }).then(r => r.json());
let recorder, stream, captions, original = Promise.resolve(), produced = 0, started = 0;
const contexts = [];
const allContexts = [];
const openedRuns = [];
window.AudioContext = new Proxy(window.AudioContext, { construct(target, args) {
  const context = Reflect.construct(target, args); allContexts.push(context); return context;
} });
function tone(frequency) {
  const context = contexts[0] || new AudioContext();
  if (!contexts.length) contexts.push(context);
  const oscillator = context.createOscillator(); oscillator.frequency.value = frequency;
  const gain = context.createGain(); gain.gain.value = 0.1;
  const destination = context.createMediaStreamDestination();
  oscillator.connect(gain).connect(destination); oscillator.start();
  void context.resume();
  return destination.stream;
}
document.getElementById('start').disabled = false;
document.getElementById('start').onclick = () => {
  stream = tone(440);
  recorder = new MediaRecorder(stream, { mimeType: 'audio/webm;codecs=opus' });
  captions = createCaptionInput({ enabled: true, onChange: event => {
    if (event.kind === "running") openedRuns.push(event.value.run);
  } });
  captions.update({ kind: 'recording', stream, sid: null });
  recorder.ondataavailable = e => {
    if (!e.data.size) return;
    const sequence = produced++;
    original = original.then(async () => {
      const response = await fetch('/api/meetings/chunk?session_id=' + sid + '&seq=' + sequence, {
        method: 'POST', headers: { 'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/octet-stream' }, body: e.data,
      });
      if (!response.ok) throw new Error('original chunk ' + response.status);
    });
  };
  started = performance.now(); recorder.start(1000);
  window.started = true;
};
Object.assign(window, {
  bind: () => captions.update({ kind: 'recording', stream, sid }),
  pause: () => captions.update({ kind: 'paused' }),
  replace: () => captions.update({ kind: 'recording', stream: tone(880), sid }),
  openedRuns: () => [...openedRuns],
  closeCaption: () => captions.close(),
  openLate: () => { captions = createCaptionInput({ enabled: true }); captions.update({ kind: 'recording', stream, sid }); },
  ownedContextStates: () => allContexts.filter(c => !contexts.includes(c)).map(c => c.state),
  inputSettings: () => ({ source: stream.getAudioTracks()[0].getSettings(), contexts: allContexts.map(c => ({ sampleRate: c.sampleRate, state: c.state })) }),
  originalLive: () => recorder.state === 'recording' && stream.getTracks().every(t => t.readyState === 'live'),
  stop: async () => {
    captions.close();
    await new Promise(resolve => { recorder.onstop = resolve; recorder.stop(); });
    await original;
    const response = await fetch('/api/meetings/stop', { method: 'POST', headers: {
      'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sid, chunk_produced: produced, chunk_total: produced,
        duration_seconds: (performance.now() - started) / 1000 }) });
    if (!response.ok) throw new Error('original stop ' + response.status);
    stream.getTracks().forEach(t => t.stop());
    await Promise.all(contexts.map(c => c.close()));
    return { sid, produced };
  },
});`);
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
    const control = value => fetch(base + '/control', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) });
    const until = async predicate => {
      const deadline = Date.now() + 8000;
      let latest;
      do {
        latest = await state();
        if (predicate(latest)) return latest;
        await new Promise(resolve => setTimeout(resolve, 100));
      } while (Date.now() < deadline);
      throw new Error('native receiver predicate timed out: ' + JSON.stringify(latest));
    };
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-audio-output'] });
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const doc = await page.goto(base);
    assert.equal(doc.headers()['content-security-policy'], "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'; object-src 'none'");
    await page.getByRole('button', { name: '합성 입력 시작' }).click();
    await page.waitForFunction(() => window.started);
    await page.waitForTimeout(1200);
    assert.equal((await state()).opens, 0, 'late sid cannot capture or open a caption run');
    assert.equal(await page.evaluate(() => window.originalLive()), true);
    await page.evaluate(() => window.bind());
    const first = (await until(data => data.runs.some(r => r.frames >= 4 && r.gaps >= 2))).runs[0];
    console.log('native receiver', JSON.stringify(first));
    const frequency = first.zero_crossings * first.sample_rate / (2 * first.samples);
    assert.ok(Math.abs(frequency - 440) < 10, 'actual PCM frequency: ' + frequency);
    assert.ok(first.peak > 1000 && first.peak < 5000, 'actual PCM amplitude');
    assert.ok(first.skipped_samples >= first.sample_rate / 2, 'lost first and middle packets create real sample gaps');
    assert.ok(first.samples < first.sample_rate * 3, 'no replay of pre-binding audio');
    await control({ drops: [], stall: true });
    const attempts = (await state()).frames.length;
    await page.waitForTimeout(2600);
    const recovered = await state();
    assert.ok(recovered.frames.length > attempts + 2, 'fresh packets continue after timeout');
    assert.ok(recovered.runs[0].frames > first.frames, 'receiver gets fresh PCM after timeout');
    assert.equal(await page.evaluate(() => window.originalLive()), true);
    await page.evaluate(() => window.pause());
    await page.waitForTimeout(1200);
    const paused = (await state()).frames.length;
    await page.waitForTimeout(600);
    assert.equal((await state()).frames.length, paused, 'paused capture sends no frames');
    await page.evaluate(() => window.bind());
    await until(data => data.runs.some(r => r.frames >= 2));
    const beforeReplacement = (await state()).opens;
    const previousRun = await page.evaluate(() => window.openedRuns().at(-1));
    await page.evaluate(() => window.replace());
    await page.waitForFunction(old => window.openedRuns().at(-1) && window.openedRuns().at(-1) !== old, previousRun);
    const replacementRun = await page.evaluate(() => window.openedRuns().at(-1));
    const replacementStart = (await until(data => data.opens > beforeReplacement
      && data.runs.some(r => r.run === replacementRun && r.frames >= 3 && r.peak > 1000))).runs.find(r => r.run === replacementRun);
    const replacement = (await until(data => data.runs.some(r => r.run === replacementRun && r.frames >= replacementStart.frames + 3))).runs.find(r => r.run === replacementRun);
    assert.equal(replacement.run, replacementStart.run);
    const replacementFrequency = (replacement.zero_crossings - replacementStart.zero_crossings)
      * replacement.sample_rate / (2 * (replacement.samples - replacementStart.samples));
    console.log('replacement receiver', JSON.stringify(replacement));
    console.log('native input settings', JSON.stringify(await page.evaluate(() => window.inputSettings())));
    assert.ok(Math.abs(replacementFrequency - 880) < 10, 'replacement PCM frequency: ' + replacementFrequency);
    assert.equal(await page.evaluate(() => window.originalLive()), true);
    await page.evaluate(() => window.closeCaption());
    await page.waitForTimeout(1200);
    const closed = (await state()).frames.length;
    await page.waitForTimeout(500);
    assert.equal((await state()).frames.length, closed, 'closed capture has no late frames');
    assert.equal((await state()).runs.length, 0, 'closed capture released receiver');
    assert.ok((await page.evaluate(() => window.ownedContextStates())).every(s => s === 'closed'));
    await control({ open_delay: 0.4 });
    const beforeLate = await state();
    await page.evaluate(() => window.openLate());
    await until(data => data.opens > beforeLate.opens);
    await page.evaluate(() => window.closeCaption());
    await page.waitForTimeout(800);
    assert.equal((await state()).runs.length, 0, 'late admission was closed without installing capture');
    assert.equal((await state()).frames.length, beforeLate.frames.length, 'late callback sends no PCM');
    assert.ok((await page.evaluate(() => window.ownedContextStates())).every(s => s === 'closed'));
    await control({ open_delay: 0, frame_delay: 0.3 });
    await page.evaluate(() => window.openLate());
    const delayedStart = (await until(data => data.runs.length === 1 && data.runs[0].frames >= 2)).runs[0];
    const delayed = (await until(data => data.runs.some(r => r.run === delayedStart.run
      && r.frames >= delayedStart.frames + 4))).runs.find(r => r.run === delayedStart.run);
    assert.equal(delayed.gaps, 0, '300ms HTTP responses preserve continuous live PCM');
    assert.equal(delayed.skipped_samples, 0, 'network delay does not discard source samples');
    await control({ frame_delay: 0.8 });
    await until(data => data.runs.some(r => r.run === delayedStart.run
      && r.frames >= delayed.frames + 5));
    await control({ frame_delay: 0 });
    const buffered = (await until(data => data.runs.some(r => r.run === delayedStart.run
      && r.frames >= delayed.frames + 10))).runs.find(r => r.run === delayedStart.run);
    assert.equal(buffered.skipped_samples, 0, 'capture buffers return while frame responses are pending');
    assert.equal(await page.evaluate(() => window.originalLive()), true);
    await page.evaluate(() => window.closeCaption());
    await until(data => data.runs.length === 0);
    console.log('delayed receiver', JSON.stringify(delayed));
    const original = await page.evaluate(() => window.stop());
    const archive = await fetch(base + '/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(original) }).then(r => r.json());
    assert.equal(archive.status, 'completed');
    assert.ok(archive.seconds > 8 && archive.chunks >= 8 && archive.peak > 1000, JSON.stringify(archive));
    assert.equal(archive.chunks, original.produced);
    const worklets = (await state()).worklets;
    assert.ok(worklets >= 1, 'static worklet module served over HTTP 200');
    assert.deepEqual(errors, []);
    console.log('PASS: built native AudioWorklet PCM, first/middle loss, timeout recovery, late SID, pause/resume, stream replacement, close and decodable original');
    console.log(JSON.stringify({ pcm: first, replacement, replacementFrequency, archive, worklets, ownedHostPid: child.pid }));
  } finally {
    if (browser) await browser.close();
    if (child && child.exitCode === null && child.signalCode === null) {
      const exited = new Promise(resolve => child.once('exit', resolve));
      child.kill('SIGTERM');
      await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 4000))]);
      if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await exited; process.exitCode = 1; }
    }
    if (child && child.exitCode !== 0) process.exitCode = 1;
    if (child) console.log('CLEANUP: owned HTTP host exited', child.exitCode, child.signalCode);
    fs.rmSync(temporary, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

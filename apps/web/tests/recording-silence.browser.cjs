const path = require('node:path');
const { chromium } = require('playwright');
const { meetingWorld } = require('./meeting-world.cjs');

const shots = process.env.RM_SHOTS;
const shot = async (page, name) => { if (shots) await page.screenshot({ path: path.join(shots, `${name}.png`) }); };

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'] });
  const errors = [];

  for (const [name, viewport] of [['desktop', { width: 1280, height: 900 }], ['phone', { width: 390, height: 844 }]]) {
    const context = await browser.newContext({ viewport });
    const page = await context.newPage();
    page.on('pageerror', (e) => errors.push(e.message));
    await page.clock.install();
    await page.addInitScript(() => {
      localStorage.setItem('ax-meetings-system-audio', 'true');
      navigator.mediaDevices.getDisplayMedia = async () => {
        const ctx = new AudioContext();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        const out = ctx.createMediaStreamDestination();
        osc.connect(gain).connect(out);
        osc.start();
        await ctx.resume();
        window.__gain = gain.gain;
        const video = document.createElement('canvas').captureStream(1).getVideoTracks()[0];
        return new MediaStream([video, out.stream.getAudioTracks()[0]]);
      };
      window.MediaRecorder = class PageClockMediaRecorder extends window.MediaRecorder {
        start(timeslice) {
          super.start();
          setInterval(() => {
            if (this.state === 'recording') this.ondataavailable?.({ data: new Blob(['chunk'], { type: this.mimeType }) });
          }, timeslice);
        }
      };
    });
    await meetingWorld().install(context);
    await page.goto('https://realminute.example/');
    if (name === 'phone') await page.getByRole('button', { name: '새 회의' }).click();
    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByRole('button', { name: '일시정지', exact: true }).first().waitFor({ timeout: 10000 });
    // The shared sound plays in real time, so the faked clock moves in small steps beside it.
    const pass = async (seconds) => {
      for (let i = 0; i < seconds; i++) {
        await page.clock.runFor(1000);
        await page.waitForTimeout(500);
      }
    };
    await pass(3);
    const warning = page.getByText(/공유한 소리가 \d+분째 들어오지 않습니다/);
    await page.evaluate(() => { window.__gain.value = 0; });
    await pass(30);
    if (await warning.count()) throw new Error(`${name}: warned after 30 seconds of quiet`);
    await pass(35);
    await warning.first().waitFor({ timeout: 5000 });
    if (!(await page.title()).startsWith('⚠ 소리 없음')) throw new Error(`${name}: tab title does not say the sound is gone: ${await page.title()}`);
    await shot(page, `silence-${name}`);
    await page.evaluate(() => { window.__gain.value = 1; });
    await pass(3);
    await warning.waitFor({ state: 'detached', timeout: 5000 });
    await context.close();
  }

  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.on('pageerror', (e) => errors.push(e.message));
  const world = meetingWorld({ finished: ['Example long meeting'] });
  const meeting = [...world.sessions.values()][0];
  Object.assign(meeting, {
    duration_seconds: 12900,
    recording_started_at: '2026-10-20T10:00:00+09:00',
    recording_finish_requested: { at: '2026-10-20T04:35:00+00:00', by: 'owner@example.com' },
    recording_finish_pending: false,
    recording_upload_complete: true,
    recording_finish_unverified: true,
    recording_finish_main_unverified: true,
    audio_check: { silent: false, spans: [[7250, 12900]] },
    merge_info: { sources: [{ label: 'main', duration_sec: 12900 }, { label: 'example-backup', duration_sec: 0.8 }] },
    backup_sources: [{
      session_id: 'example-backup', owner_name: 'Example Peer', status: 'completed', upload_complete: true,
      recording_started_at: '2026-10-20T13:34:40+09:00', received_chunks: 1,
    }],
  });
  await world.install(context);
  await page.goto('https://realminute.example/');
  await page.getByText('Example long meeting').first().click();
  await page.getByText('기기별 상태').click();
  await page.getByText(/음성 보관 완료 · 본 녹음 3시간 35분 중 1초 미만만 녹음/).waitFor({ timeout: 10000 });
  await shot(page, 'backup-rows');
  await page.getByText('외 1건').click();
  await page.getByText(/소리가 녹음되지 않았습니다/).first().waitFor({ timeout: 5000 });
  await page.getByText(/예비 녹음으로도 이 구간을 채우지 못했습니다/).waitFor({ timeout: 5000 });
  await shot(page, 'backup-desktop');
  await context.close();

  if (errors.length) throw new Error(errors.join('\n'));
  console.log(JSON.stringify({ recordingSilence: 'passed' }));
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });

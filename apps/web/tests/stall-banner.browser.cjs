const { chromium } = require('playwright');
const { meetingWorld } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const world = meetingWorld({ finished: ['Example finished meeting A'] });
    const sid = 'example-stalled-elsewhere';
    const stalled = {
      session_id: sid, title: '합성 현장 회의', owner: 'recorder@example.com', owner_name: 'Example Recorder',
      status: 'recording', status_bucket: 'active', recording_source: 'portal_recording',
      recording_stalled: true, audio_silence_sec: 180, note_revision: 'r1',
    };
    world.sessions.set(sid, stalled);
    await world.install(context);
    const page = await context.newPage();
    await page.goto('https://realminute.example/#past-example-finished-1');
    await page.getByText('Example finished meeting A').first().waitFor({ timeout: 5000 });
    world.announce(stalled);

    const banner = page.getByTestId('global-notice');
    await banner.getByText('「합성 현장 회의」 녹음 업로드가 끊겼습니다. 녹음한 기기를 확인하세요.').waitFor({ timeout: 5000 });
    const row = page.getByRole('listitem').filter({ hasText: '합성 현장 회의' });
    await row.getByText('업로드 끊김', { exact: true }).waitFor({ timeout: 5000 });

    await banner.getByRole('button', { name: '닫기', exact: true }).click();
    await banner.waitFor({ state: 'hidden' });
    await row.getByText('업로드 끊김', { exact: true }).waitFor({ timeout: 5000 });

    await page.reload();
    await page.getByText('Example finished meeting A').first().waitFor({ timeout: 5000 });
    world.announce(stalled);
    await banner.getByRole('button', { name: '회의 열기', exact: true }).click();
    await page.getByText(/녹음 업로드가 .*째 끊겼습니다/).first().waitFor({ timeout: 5000 });
    await banner.waitFor({ state: 'hidden' });

    await page.goto('https://realminute.example/#past-example-finished-1');
    await banner.getByText(/녹음 업로드가 끊겼습니다/).waitFor({ timeout: 5000 });
    Object.assign(stalled, { recording_stalled: false, audio_silence_sec: 0 });
    world.announce(stalled);
    await banner.waitFor({ state: 'hidden' });
    await page.getByText('업로드 끊김', { exact: true }).waitFor({ state: 'hidden', timeout: 5000 });
    console.log('PASS: a stalled recording in another meeting is announced at the top until it is opened, closed or recovers');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

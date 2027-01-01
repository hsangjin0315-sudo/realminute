const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext();
    const world = meetingWorld({ finished: [] });
    const sid = 'example-stalled-relay';
    const session = {
      session_id: sid, title: '합성 클라우드 녹음', owner: 'recorder@example.com',
      status: 'recording', status_bucket: 'active', recording_source: 'portal_recording',
      recording_relay: 'cloud', recording_stalled: true, audio_silence_sec: 180, note_revision: 'r1',
    };
    world.sessions.set(sid, session);
    await world.install(context);
    const stops = [];
    await context.route('**/api/meetings/stop-stalled', async (route) => {
      stops.push(route.request().postDataJSON());
      Object.assign(session, { status: 'completed', recording_stalled: false, stop_reason: 'auto' });
      await route.fulfill({ json: { ok: true, session } });
    });
    const page = await context.newPage();
    await page.goto('https://realminute.example/#past-' + sid);
    const notice = page.getByText(/녹음 업로드가 .*째 끊겼습니다/).last();
    await notice.waitFor({ timeout: 5000 });
    const stop = page.getByRole('button', { name: '녹음 마치기', exact: true });
    await stop.click({ timeout: 5000 });
    await page.getByRole('button', { name: '지금 마치기', exact: true }).click();
    await notice.waitFor({ state: 'hidden' });
    assert.deepEqual(stops, [{ session_id: sid }]);
    console.log('PASS: another device can end a stalled cloud recording');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

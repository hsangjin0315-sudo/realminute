// Synthetic browser checks for the finished-meeting screen: transcript lines seek and play, the current line is
// highlighted, follow switches off on a manual scroll, the player says why it cannot play, and minutes timestamps
// become chips. No meeting service, model or real microphone is used. The audio is generated here with ffmpeg and
// never written into the repository.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { chromium } = require('playwright');
const { readInfo } = require('./info-wire.cjs');
const root = path.resolve(__dirname, '../dist');

const SECONDS = 60;
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-review-player-'));
function makeWebm(name, live) {
  const file = path.join(tmp, name);
  execFileSync('ffmpeg', ['-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', `sine=frequency=330:duration=${SECONDS}`,
    '-c:a', 'libopus', '-f', 'webm', ...(live ? ['-live', '1'] : []), file]);
  return fs.readFileSync(file);
}

const session = {
  session_id: 'demo-review', title: 'Demo review meeting', status: 'completed', review_stage: 'review_pending',
  minutes_current_version: 1, minutes_versions: [1], meeting_date: '2026-10-15', created_at: '2026-10-15T09:00:00',
  duration_seconds: SECONDS, transcribe_status: 'completed', project: 'Demo project',
};
const secondSession = { ...session, session_id: 'demo-review-2', title: 'Second review meeting' };
// One line per second. Raw speaker ids must never reach the screen.
const segments = Array.from({ length: SECONDS }, (_, i) => ({
  speaker: i % 2 ? 'spk_2' : 'spk_1', start_sec: i, end_sec: i + 1, text: `Synthetic line number ${i}`,
}));
const html = '<h1>Demo review meeting</h1><p>Started at 13:30 sharp.</p><p>Budget decision [00:40] recorded, follow-up 00:00:12 noted, off-range [01:59:00] ignored.</p>';

async function open(browser, { audio, width = 1280, height = 900, internal = false, twoSessions = false }) {
  const context = await browser.newContext({ viewport: { width, height } });
  await context.addInitScript(() => {
    const create = document.createElement.bind(document);
    document.createElement = function (tag, ...rest) {
      const el = create(tag, ...rest);
      if (String(tag).toLowerCase() === 'audio') window.__testAudio = el;
      return el;
    };
  });
  const state = { audioRequests: 0, ranges: [] };
  await context.route('**/*', async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: `<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app"${internal ? '' : ' data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"'}></div><script type="module" src="/meetings-app.js"></script></html>` });
    if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(root + p) });
    if (p.endsWith('/audio')) {
      state.audioRequests += 1;
      const mode = typeof audio === 'function' ? audio(state) : audio;
      if (mode.gate) await mode.gate;
      if (mode.status) return route.fulfill({ status: mode.status, contentType: 'application/json', body: JSON.stringify({ ok: false, error: 'Synthetic failure' }) });
      const body = mode.body, range = request.headers().range;
      const m = range && /bytes=(\d*)-(\d*)/.exec(range);
      if (m) {
        const start = m[1] === '' ? 0 : Number(m[1]);
        const end = Math.min(m[2] === '' ? body.length - 1 : Number(m[2]), body.length - 1);
        state.ranges.push(range);
        return route.fulfill({ status: 206, contentType: 'audio/webm', headers: { 'Accept-Ranges': 'bytes', 'Content-Range': `bytes ${start}-${end}/${body.length}` }, body: body.subarray(start, end + 1) });
      }
      return route.fulfill({ status: 200, contentType: 'audio/webm', headers: { 'Accept-Ranges': 'bytes' }, body });
    }
    let data = { ok: true };
    const requested = url.searchParams.get('id') ?? url.searchParams.get('session_id');
    const activeSession = requested === secondSession.session_id ? secondSession : session;
    if (p.endsWith('/sessions')) data = { ok: true, sessions: twoSessions ? [session, secondSession] : [session], total: twoSessions ? 2 : 1 };
    if (p.endsWith('/session')) data = { ok: true, session: {
      ...activeSession,
      rebuild_recommendations: {
        can_retranscribe: true, can_rewrite: true,
        speech_language_changed: internal, transcript_changed: false, meeting_info_changed: internal,
      },
    } };
    if (p.endsWith('/profile-options')) data = { ok: true, audiences: [] };
    if (p.endsWith('/projects')) data = { ok: true, projects: [] };
    if (p.endsWith('/inputs')) {
      const inputs = readInfo({ session, participants: '' });
      inputs.info.speech_language = { value: 'ko', token: 'example-speech-ko' };
      data = { ok: true, ...inputs, memo_rev: 0, memo_lines: [] };
    }
    if (p.endsWith('/versions')) data = { ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }], trace: { actual_author: { md: 'author.md' } } }] } };
    if (p.endsWith('/html')) data = { ok: true, version: 1, html };
    if (p.endsWith('/minutes')) data = { ok: true, version: 1, minutes: '# Demo review meeting' };
    if (p.endsWith('/chat')) data = { ok: true, messages: [], stage: 'review_pending' };
    if (p.endsWith('/transcript/segments')) data = { ok: true, segments, count: segments.length, total: segments.length, next_offset: null };
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto('https://review.realminute.example/');
  await page.getByText('Demo review meeting', { exact: true }).first().click();
  await page.locator('section[aria-label="녹취"]').waitFor({ state: 'attached' });
  return { context, page, errors, state };
}

const slider = (page) => page.getByRole('slider', { name: '재생 위치' });
const sliderValue = (page) => slider(page).inputValue().then(Number);
const line = (page, i) => page.getByRole('button', { name: new RegExp(`Synthetic line number ${i}$`) });

async function playingChecks(browser) {
  const { context, page, errors } = await open(browser, { audio: { body: makeWebm('seek.webm', false) } });
  try {
    // The line list uses 화자 N, never the raw ids.
    await line(page, 0).waitFor();
    // Opening a meeting must not flag its own history as a new conversation.
    await page.waitForTimeout(500);
    assert.equal(await page.locator('[role="radiogroup"] [role="img"][aria-label="새 내용"]').count(), 0, 'unread dot on a freshly opened meeting');
    const text = await page.locator('body').innerText();
    assert.equal(/spk_\d/.test(text), false, 'raw speaker id leaked');
    assert.ok(text.includes('화자 1') && text.includes('화자 2'));
    // The slider follows the ARIA slider pattern once metadata is in.
    await page.waitForFunction(() => !document.querySelector('[aria-label="재생 위치"]')?.disabled);
    assert.equal(await slider(page).getAttribute('aria-valuetext'), '0초 / 1분');

    // Clicking a line seeks and plays.
    await line(page, 30).click();
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    await page.waitForFunction(() => Number(document.querySelector('[aria-label="재생 위치"]').value) >= 30);
    assert.ok(await sliderValue(page) >= 30);
    // The current line is highlighted (aria-current) and only one line is.
    await page.waitForFunction(() => document.querySelectorAll('[aria-label="녹취 줄 목록"] [aria-current="true"]').length === 1);
    const current = await page.locator('[aria-label="녹취 줄 목록"] [aria-current="true"]').innerText();
    const n = Number(/line number (\d+)/.exec(current)[1]);
    assert.ok(n >= 30 && n <= 33, `highlighted line ${n}`);
    // The highlight moves on with playback.
    await page.waitForFunction((from) => {
      const el = document.querySelector('[aria-label="녹취 줄 목록"] [aria-current="true"]');
      return el && Number(/line number (\d+)/.exec(el.textContent)[1]) > from;
    }, n, { timeout: 8000 });

    // Space pauses even when the clicked line still has focus (it must not re-press the line).
    await line(page, 31).focus();
    await page.keyboard.press('Space');
    await page.getByRole('button', { name: '재생' }).waitFor();
    await page.keyboard.press('Space');
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    // Space toggles play/pause, but not while typing in the search box.
    await page.mouse.click(5, 5);
    await page.keyboard.press('Space');
    await page.getByRole('button', { name: '재생' }).waitFor();
    await page.keyboard.press('Space');
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    await page.getByRole('searchbox', { name: '녹취에서 찾기' }).fill('number 4');
    await page.keyboard.press('Space');
    assert.equal(await page.getByRole('searchbox', { name: '녹취에서 찾기' }).inputValue(), 'number 4 ');
    assert.equal(await page.getByRole('button', { name: '일시정지' }).count(), 1, 'Space typed in the box must not pause');
    // Search shows a count and steps through matches.
    await page.getByRole('searchbox', { name: '녹취에서 찾기' }).fill('number 4');
    await page.getByText('1/11', { exact: true }).waitFor();
    await page.getByRole('button', { name: '다음 결과' }).click();
    await page.getByText('2/11', { exact: true }).waitFor();
    await page.getByRole('searchbox', { name: '녹취에서 찾기' }).fill('');

    // Follow: on while nothing was scrolled, off after a manual wheel, back on with 「현재 위치로」.
    const follow = page.getByRole('button', { name: /^따라가기/ });
    // Jumping to a search match leaves follow mode (the reader chose where to look).
    assert.equal(await follow.getAttribute('aria-pressed'), 'false');
    await page.getByRole('button', { name: '현재 위치로' }).click();
    await line(page, 45).click();
    await page.waitForFunction(() => document.querySelector('[aria-label="녹취 줄 목록"]').scrollTop > 0);
    assert.equal(await follow.getAttribute('aria-pressed'), 'true');
    const list = page.getByLabel('녹취 줄 목록');
    const box = await list.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    const scrollHeight = await list.evaluate((el) => el.scrollHeight);
    await page.mouse.wheel(0, -scrollHeight);
    await page.waitForFunction(() => document.querySelector('[aria-label="녹취 줄 목록"]').scrollTop === 0);
    assert.equal(await follow.getAttribute('aria-pressed'), 'false');
    assert.match(await follow.innerText(), /꺼짐/);
    const top = await list.evaluate((el) => el.scrollTop);
    // The current line changes (playback goes on) while follow is off: the list must not move.
    const before = await page.locator('[aria-label="녹취 줄 목록"] [aria-current="true"]').textContent();
    await page.waitForFunction((b) => {
      const el = document.querySelector('[aria-label="녹취 줄 목록"] [aria-current="true"]');
      return !!el && el.textContent !== b;
    }, before, { timeout: 8000 });
    assert.equal(await list.evaluate((el) => el.scrollTop), top, 'list moved although follow is off');
    await page.getByRole('button', { name: '현재 위치로' }).click();
    assert.equal(await follow.getAttribute('aria-pressed'), 'true');
    await page.waitForFunction(() => document.querySelector('[aria-label="녹취 줄 목록"]').scrollTop > 0);

    // Minutes timestamps become chips; a clock time and an out-of-range value do not.
    const chips = page.locator('.minutes-doc .ts-chip');
    await chips.first().waitFor();
    assert.deepEqual(await chips.allInnerTexts(), ['[00:40]', '00:00:12']);
    await page.getByRole('button', { name: '더 보기' }).waitFor();
    await chips.first().click();
    await page.waitForFunction(() => Number(document.querySelector('[aria-label="재생 위치"]').value) >= 40);

    await page.getByRole('button', { name: '더 보기' }).click();
    await page.getByRole('menuitem', { name: '녹취록 다시 전사', exact: true }).waitFor();
    await page.keyboard.press('Escape');
    const speech = page.getByRole('button', { name: /^대화 언어 한국어$/ });
    await speech.click();
    await page.getByRole('dialog').getByText('대화 언어', { exact: true }).waitFor();
    await page.keyboard.press('Escape');
    await page.getByRole('dialog').waitFor({ state: 'detached' });
    await speech.and(page.locator(':focus')).waitFor();
    await page.getByRole('button', { name: '더 보기' }).click();
    await page.getByRole('menuitem', { name: '삭제' }).click();
    const deleteAction = page.getByRole('menu').getByRole('menuitem', { name: '길게 눌러 삭제', exact: true });
    await deleteAction.focus();
    assert.equal(await deleteAction.evaluate((el) => el === document.activeElement), true);
    await page.keyboard.press('Escape');
    await page.getByRole('menu').waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: '더 보기', exact: true }).and(page.locator(':focus')).waitFor();

    // The old modal and raw bundle text are gone; no internal ids on screen.
    const body = await page.locator('body').innerText();
    assert.equal(/ax:session-inputs|memo_blocks\.json|demo-review/.test(body), false);
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

async function failureChecks(browser) {
  let broken = true;
  const ok = makeWebm('retry.webm', false);
  const { context, page, errors } = await open(browser, { audio: () => (broken ? { status: 500 } : { body: ok }) });
  try {
    await page.getByText(/음성을 재생하지 못했습니다/).waitFor();
    assert.match(await page.getByRole('alert').filter({ hasText: '음성을 재생하지 못했습니다' }).innerText(), /오류 500/);
    assert.equal(await page.getByRole('link', { name: '녹음 내려받기' }).getAttribute('href'), '/api/meetings/audio?session_id=demo-review');
    // A line click does not pretend to play.
    await line(page, 10).click();
    assert.equal(await page.getByRole('button', { name: '일시정지' }).count(), 0);
    broken = false;
    await page.getByRole('button', { name: '다시 불러오기', exact: true }).click();
    await page.waitForFunction(() => !document.querySelector('[aria-label="재생 위치"]')?.disabled && document.querySelector('[aria-label="재생 위치"]'));
    assert.equal(await page.getByText(/음성을 재생하지 못했습니다/).count(), 0);
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

async function queuedSeekChecks(browser) {
  // The file is held back: the slider is disabled and the play button busy; a line click is queued
  // and starts from that line once the file is ready.
  let release;
  const gate = new Promise((r) => { release = r; });
  const { context, page, errors } = await open(browser, { audio: { body: makeWebm('slow.webm', false), gate } });
  try {
    await page.getByRole('button', { name: '음성을 불러오는 중' }).waitFor();
    assert.equal(await slider(page).isDisabled(), true);
    await line(page, 30).click();
    await page.getByText('준비되면 00:00:30부터 재생합니다.').waitFor();
    release();
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    await page.waitForFunction(() => Number(document.querySelector('[aria-label="재생 위치"]').value) >= 30);
    assert.deepEqual(errors, []);
  } finally {
    release();
    await context.close();
  }
}

async function unseekableChecks(browser) {
  const { context, page, errors } = await open(browser, { audio: { body: makeWebm('live.webm', true) } });
  try {
    // A recording without length or index: play only, with a short note.
    await page.getByText(/재생용 파일을 준비하는 중입니다/).waitFor();
    assert.equal(await slider(page).isDisabled(), true);
    await line(page, 5).click();
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

async function internalMenuChecks(browser) {
  // The internal edition keeps the wiki and run-record entries, now inside the ⋯ menu.
  const { context, page, errors } = await open(browser, { audio: { body: makeWebm('seek.webm', false) }, internal: true });
  try {
    const recommendation = page.locator('section[data-notice="warn"]').filter({ has: page.getByRole('status') });
    await recommendation.getByRole('button', { name: '녹취록 다시 전사', exact: true }).waitFor();
    await recommendation.getByRole('button', { name: '회의록 다시 작성', exact: true }).waitFor();
    await page.getByRole('button', { name: '더 보기', exact: true }).click();
    const items = await page.getByRole('menuitem').allInnerTexts();
    assert.deepEqual(items.slice(0, 2).map((text) => text.replace(/추천$/, '').trim()), ['녹취록 다시 전사', '회의록 다시 작성']);
    for (const name of ['녹취록 다시 전사 추천', '회의록 다시 작성 추천']) {
      await page.getByRole('menuitem', { name, exact: true }).waitFor();
    }
    for (const want of ['이 정보로 새 회의', '작성 실행 기록', '확정', '위키에 반영', '삭제']) {
      assert.ok(items.some((t) => t.includes(want)), `menu lacks ${want}: ${items.join(' | ')}`);
    }
    assert.ok(!items.some((t) => t.includes('녹취와 비교')), 'transcript compare was removed');
    assert.ok(!items.some((t) => t.trim() === '사진'), 'photos moved to the materials section');
    assert.equal(items.at(-1).trim(), '삭제', 'delete must be last');
    assert.match(await page.getByRole('menuitem', { name: '작성 실행 기록' }).getAttribute('href'), /minutes\/trace\?session_id=demo-review&version=1&kind=author/);
    await page.getByRole('menuitem', { name: '확정' }).click();
    await page.getByRole('dialog').waitFor();
    await page.getByRole('dialog').getByRole('button', { name: /취소|닫기/ }).first().click();
    await page.getByRole('dialog').waitFor({ state: 'detached' });
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

async function phoneChecks(browser) {
  const { context, page, errors } = await open(browser, { audio: { body: makeWebm('seek.webm', false) }, width: 390, height: 844 });
  try {
    // The segmented switch: 회의록 · 녹취 · 메모 · 대화. Lines are at least 44px tall.
    await page.getByRole('radiogroup', { name: '보기 전환' }).waitFor();
    for (const name of ['회의록', '녹취', '메모', '대화']) assert.equal(await page.getByRole('radio', { name: new RegExp(name) }).count(), 1, name);
    await page.getByRole('radio', { name: '녹취' }).click();
    await line(page, 3).waitFor();
    assert.ok((await line(page, 3).boundingBox()).height >= 44, 'transcript line is shorter than 44px');
    await line(page, 20).click();
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, 'overflow at 390');
    await page.getByRole('radio', { name: '대화' }).click();
    await page.locator('section[aria-label="녹취"]').waitFor({ state: 'hidden' });
    await page.getByRole('radio', { name: '회의록' }).click();
    await page.getByText('Budget decision', { exact: false }).first().waitFor();
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

const muteButton = (page, muted) => page.getByRole('button', { name: muted ? '음소거 해제' : '음소거', exact: true });
const SAFE_VOLUME = 0.8;

async function switchMeeting(page, sid) {
  await page.evaluate((id) => { location.hash = `#past-${id}`; window.dispatchEvent(new PopStateEvent('popstate')); }, sid);
  await page.waitForFunction((id) => new URL(window.__testAudio?.src || 'http://example.invalid').searchParams.get('session_id') === id, sid);
}

async function muteCycle(page, volume, expected) {
  await page.evaluate((v) => { window.__testAudio.volume = v; }, volume);
  await muteButton(page, false).click();
  assert.equal(await page.evaluate(() => window.__testAudio.muted), true, `muted at volume ${volume}`);
  assert.equal(await page.evaluate(() => window.__testAudio.volume), volume, `volume kept on mute ${volume}`);
  await muteButton(page, true).click();
  assert.equal(await page.evaluate(() => window.__testAudio.muted), false, `unmuted at volume ${volume}`);
  assert.equal(await page.evaluate(() => window.__testAudio.volume), expected, `volume ${expected} restored`);
}

async function muteRestoreChecks(browser) {
  const { context, page, errors } = await open(browser, { audio: { body: makeWebm('mute.webm', false) }, twoSessions: true });
  try {
    // Playback, rate and seek still work alongside the mute control.
    await page.getByRole('button', { name: '10초 앞으로' }).click();
    assert.ok(await sliderValue(page) >= 10);
    await page.getByRole('button', { name: '10초 뒤로' }).click();
    assert.ok(await sliderValue(page) < 10);
    await page.getByRole('combobox', { name: /재생 속도/ }).click();
    await page.getByRole('option', { name: '1.5×' }).click();
    assert.equal(await page.evaluate(() => window.__testAudio.playbackRate), 1.5);
    await page.getByRole('button', { name: '재생', exact: true }).click();
    await page.getByRole('button', { name: '일시정지' }).waitFor();
    const before = await sliderValue(page);
    await page.waitForFunction((from) => Number(document.querySelector('[aria-label="재생 위치"]').value) > from, before, { timeout: 8000 });

    // Volume 0, mid and max: mute then unmute restores the previous volume, or exactly 0.8 from 0.
    await muteCycle(page, 0, SAFE_VOLUME);
    await muteCycle(page, 0.4, 0.4);
    await muteCycle(page, 1, 1);

    // A volume change made without muting is synced and kept when switching meetings.
    await page.evaluate(() => { window.__testAudio.volume = 0.35; });
    await switchMeeting(page, 'demo-review-2');
    assert.equal(await page.evaluate(() => window.__testAudio.muted), false);
    assert.equal(await page.evaluate(() => window.__testAudio.volume), 0.35, 'unmuted volume kept on meeting switch');
    assert.equal(await page.evaluate(() => window.__testAudio.playbackRate), 1.5, 'rate kept on meeting switch');

    // Mute preference, prior volume and rate stay across a meeting switch and a reload while muted.
    await page.evaluate(() => { window.__testAudio.volume = 0.4; });
    await muteButton(page, false).click();
    await switchMeeting(page, 'demo-review');
    assert.equal(await page.evaluate(() => window.__testAudio.muted), true, 'mute kept on meeting switch');
    assert.equal(await page.evaluate(() => window.__testAudio.volume), 0.4, 'volume kept on meeting switch');
    assert.equal(await page.evaluate(() => window.__testAudio.playbackRate), 1.5, 'rate kept on meeting switch');
    await page.reload();
    await page.waitForFunction(() => !document.querySelector('[aria-label="재생 위치"]')?.disabled && !!window.__testAudio);
    assert.equal(await page.evaluate(() => window.__testAudio.muted), true, 'mute kept on reload');
    assert.equal(await page.evaluate(() => window.__testAudio.volume), 0.4, 'prior volume kept on reload');
    assert.equal(await page.evaluate(() => window.__testAudio.playbackRate), 1.5, 'rate kept on reload');
    await muteButton(page, true).click();
    assert.equal(await page.evaluate(() => window.__testAudio.muted), false);
    assert.equal(await page.evaluate(() => window.__testAudio.volume), 0.4, 'prior volume restored after reload unmute');

    // Volume 0 before muting: reload while muted keeps 0 and unmuting restores exactly 0.8.
    await page.evaluate(() => { window.__testAudio.volume = 0; });
    await muteButton(page, false).click();
    await page.reload();
    await page.waitForFunction(() => !document.querySelector('[aria-label="재생 위치"]')?.disabled && !!window.__testAudio);
    assert.equal(await page.evaluate(() => window.__testAudio.muted), true, 'mute kept on reload at volume 0');
    assert.equal(await page.evaluate(() => window.__testAudio.volume), 0, 'volume 0 kept on reload');
    assert.equal(await page.evaluate(() => window.__testAudio.playbackRate), 1.5, 'rate kept on reload at volume 0');
    await muteButton(page, true).click();
    assert.equal(await page.evaluate(() => window.__testAudio.muted), false);
    assert.equal(await page.evaluate(() => window.__testAudio.volume), SAFE_VOLUME, 'safe default 0.8 restored from volume 0');
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-audio-output', '--autoplay-policy=no-user-gesture-required'] });
  try {
    await playingChecks(browser);
    await failureChecks(browser);
    await queuedSeekChecks(browser);
    await unseekableChecks(browser);
    await internalMenuChecks(browser);
    await phoneChecks(browser);
    await muteRestoreChecks(browser);
    console.log('Review player browser checks passed: line click seeks and plays, current line, follow, search, Space, error and retry, cue-less recording, chips, phone tabs, mute restore.');
  } finally {
    await browser.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

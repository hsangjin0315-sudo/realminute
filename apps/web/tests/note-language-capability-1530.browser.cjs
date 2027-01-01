const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const { readInfo } = require('./info-wire.cjs');
const { memoRead } = require('./memo-wire.cjs');

const root = path.resolve(__dirname, '../dist');
const unavailable = '이 회의의 대화 언어 변경을 지원하지 않습니다. 언어를 바꾸려면 운영자에게 문의해 주세요.';

async function openMeeting(browser, { capability, sessionLanguage, failWrites = false }) {
  const session = {
    session_id: 'demo-language-capability', title: 'Demo language meeting',
    status: 'completed', review_stage: 'review_pending', note_revision: 'demo-revision',
    minutes_current_version: 1, minutes_versions: [1], duration_seconds: 60,
    transcribe_status: 'completed',
    ...(sessionLanguage ? { speech_language: sessionLanguage } : {}),
  };
  let storedLanguage = sessionLanguage ?? 'ko';
  const writes = [];
  const errors = [];
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on('pageerror', (error) => errors.push(error.message));
  const languageToken = () => capability === 'empty-token' ? '' : `language:${storedLanguage}`;
  const inputs = () => {
    const result = readInfo({ session, participants: '' });
    if (capability !== 'missing') {
      result.info.speech_language = { value: storedLanguage, token: languageToken() };
      result.info_rev += `:${storedLanguage}`;
    }
    return result;
  };
  await context.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const p = url.pathname;
    const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(root + p) });
    if (p.endsWith('/sessions')) return json({ ok: true, sessions: [session], total: 1 });
    if (p.endsWith('/session')) return json({ ok: true, session });
    if (p.endsWith('/inputs')) return json({ ok: true, ...inputs(), ...memoRead([]) });
    if (p.endsWith('/memo') && request.method() === 'POST') {
      const body = request.postDataJSON();
      writes.push({ body, revision: request.headers()['x-meeting-revision'] });
      assert.deepEqual(Object.keys(body.info_cas), ['speech_language']);
      const entry = body.info_cas.speech_language;
      assert.equal(capability, 'supported');
      assert.equal(entry.base, languageToken());
      assert.equal(typeof entry.write, 'string');
      assert.ok(entry.write.length > 0);
      if (failWrites) return json({ ok: false, error: '합성 저장 오류' }, 500);
      const before = inputs().info_rev;
      storedLanguage = entry.value;
      session.speech_language = storedLanguage;
      return json({
        ok: true, session_id: session.session_id, info_rev_before: before,
        info_rev: inputs().info_rev,
        info_results: { speech_language: { status: 'ok', value: storedLanguage, token: languageToken() } },
      });
    }
    if (p.endsWith('/profile-options')) return json({ ok: true, audiences: [] });
    if (p.endsWith('/projects')) return json({ ok: true, projects: [] });
    if (p.endsWith('/versions')) return json({ ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }], trace: {} }] } });
    if (p.endsWith('/html')) return json({ ok: true, version: 1, html: '<h1>Demo language meeting</h1>' });
    if (p.endsWith('/minutes')) return json({ ok: true, version: 1, minutes: '# Demo language meeting' });
    if (p.endsWith('/chat')) return json({ ok: true, messages: [], stage: 'review_pending' });
    if (p.endsWith('/transcript/segments')) return json({
      ok: true, segments: [{ speaker: 'spk_1', start_sec: 0, end_sec: 1, text: 'Synthetic sentence' }],
      count: 1, total: 1, next_offset: null,
    });
    return json({ ok: true });
  });
  const ready = async () => {
    await page.locator('section[aria-label="녹취"]').waitFor({ state: 'attached' });
  };
  const reload = async () => { await page.reload(); await ready(); };
  try {
    await page.goto('https://language.realminute.example/');
    await page.getByText(session.title, { exact: true }).first().click();
    await ready();
    return { context, page, writes, errors, reload, stored: () => storedLanguage };
  } catch (error) {
    await context.close();
    throw error;
  }
}

async function chooseEnglish(page) {
  await page.locator('#header-past-speech-lang').click();
  const sheet = page.getByRole('dialog').filter({ has: page.getByRole('searchbox', { name: '언어 검색' }) });
  await sheet.getByRole('list', { name: '언어 목록' }).getByRole('button', { name: '영어', exact: true }).click();
  await sheet.getByRole('button', { name: '한국어 빼기', exact: true }).click();
  await sheet.getByRole('button', { name: '완료', exact: true }).click();
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    for (const fixture of [
      { capability: 'missing', label: '한국어', expected: 'ko' },
      { capability: 'missing', sessionLanguage: 'uz', label: '우즈베크어', expected: 'uz' },
      { capability: 'empty-token', label: '한국어', expected: 'ko' },
    ]) {
      const screen = await openMeeting(browser, fixture);
      try {
        for (let pass = 0; pass < 2; pass++) {
          const trigger = screen.page.getByRole('button', { name: `대화 언어 ${fixture.label}`, exact: true });
          await trigger.waitFor();
          await screen.page.waitForFunction(
            (el) => el instanceof HTMLButtonElement && !el.disabled,
            await trigger.elementHandle(),
          );
          assert.equal(await trigger.isDisabled(), false);
          assert.equal(await trigger.getAttribute('title'), unavailable);
          assert.equal(await trigger.getAttribute('aria-describedby'), 'header-past-language-unavailable');
          assert.equal(await screen.page.locator('#header-past-language-unavailable').textContent(), unavailable);
          await trigger.focus();
          await screen.page.keyboard.press('Enter');
          const dialog = screen.page.getByRole('dialog');
          await dialog.getByText(unavailable, { exact: true }).waitFor();
          assert.equal(await dialog.getByRole('button', { name: '저장', exact: true }).count(), 0);
          assert.equal(await dialog.locator('#header-past-speech-lang').count(), 0);
          await screen.page.keyboard.press('Escape');
          await dialog.waitFor({ state: 'detached' });
          await trigger.and(screen.page.locator(':focus')).waitFor();
          await screen.page.getByRole('button', { name: '00:00:00 화자 1: Synthetic sentence', exact: true }).waitFor();
          assert.equal(screen.stored(), fixture.expected);
          assert.deepEqual(screen.writes, []);
          if (pass === 0) await screen.reload();
        }
        assert.deepEqual(screen.errors, []);
      } finally {
        await screen.context.close();
      }
    }

    const supported = await openMeeting(browser, { capability: 'supported' });
    try {
      const page = supported.page;
      const trigger = page.getByRole('button', { name: '대화 언어 한국어', exact: true });
      await trigger.click();
      const save = page.getByRole('button', { name: '저장', exact: true });
      assert.equal(await save.isDisabled(), true);
      await chooseEnglish(page);
      const response = page.waitForResponse((r) => r.url().endsWith('/memo') && r.request().method() === 'POST');
      await save.click();
      assert.equal((await response).status(), 200);
      await page.getByRole('radiogroup', { name: '오른쪽 칸 전환' }).getByRole('radio', { name: /^메모/ }).click();
      await page.getByText(/^저장됨 /).first().waitFor();
      assert.equal(supported.stored(), 'en');
      assert.equal(supported.writes.length, 1);
      assert.equal(supported.writes[0].body.info_cas.speech_language.value, 'en');
      assert.equal(supported.writes[0].revision, 'demo-revision');
      await supported.reload();
      await page.getByRole('button', { name: '대화 언어 영어', exact: true }).click();
      assert.equal(await page.locator('#header-past-speech-lang').textContent(), '영어');
      assert.equal(await page.getByRole('button', { name: '저장', exact: true }).isDisabled(), true);
      assert.deepEqual(supported.errors, []);
    } finally {
      await supported.context.close();
    }

    const failed = await openMeeting(browser, { capability: 'supported', failWrites: true });
    try {
      await failed.page.getByRole('button', { name: '대화 언어 한국어', exact: true }).click();
      await chooseEnglish(failed.page);
      const response = failed.page.waitForResponse((r) => r.url().endsWith('/memo') && r.request().method() === 'POST');
      await failed.page.getByRole('button', { name: '저장', exact: true }).click();
      assert.equal((await response).status(), 500);
      await failed.page.getByRole('radiogroup', { name: '오른쪽 칸 전환' }).getByRole('radio', { name: /^메모/ }).click();
      await failed.page.getByText('저장하지 못했습니다: 합성 저장 오류', { exact: false }).first().waitFor();
      assert.equal(failed.stored(), 'ko');
      assert.deepEqual(failed.errors, []);
    } finally {
      await failed.context.close();
    }
    console.log('PASS note-language-capability-1530: truthful fallback, token-safe persistence and save failure');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

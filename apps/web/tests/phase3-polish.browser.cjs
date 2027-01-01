// Synthetic browser checks for the phase 3 polish: on a phone the return-to-recording pill stacks above the review player,
// touch targets are at least 44px, a meeting without minutes shows one visible primary action, a trashed meeting says so,
// the delete confirmation never asks for a session id, and internal words stay out of regular views.
// No meeting service, model or real microphone is used (Chromium fake media device and route interception only).
const assert = require('node:assert/strict');
const { memoRead, memoStore } = require('./memo-wire.cjs');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');
const { readInfo } = require('./info-wire.cjs');

const base = { status: 'completed', meeting_date: '2026-10-15', created_at: '2026-10-15T09:00:00', duration_seconds: 60, transcribe_status: 'completed', project: 'Demo project' };
const sessions = [
  { ...base, session_id: 'demo-done', title: 'Demo done meeting', review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1] },
  { ...base, session_id: 'demo-failed', title: 'Demo failed meeting', review_stage: 'failed' },
  { ...base, session_id: 'demo-untitled', title: '', review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1] },
  { ...base, session_id: 'demo-low', title: 'Demo low transcript meeting', review_stage: 'transcript_low' },
  { ...base, session_id: 'demo-idle', title: 'Demo idle meeting', duration_seconds: 120 },
  { ...base, session_id: 'demo-trash', title: 'Demo trashed meeting', status: 'deleted', status_bucket: 'deleted', review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1] },
];
const html = '<h1>Demo</h1><h2>Example agenda</h2><p>Started at 13:30 sharp.</p>' + '<p>Filler line.</p>'.repeat(40);
const segments = Array.from({ length: 10 }, (_, i) => ({ speaker: 'spk_1', start_sec: i, end_sec: i + 1, text: `Synthetic line ${i}` }));

async function open(browser, { width, height, many = false, authorChoices }) {
  const phone = width < 500;
  const context = await browser.newContext({ viewport: { width, height }, permissions: ['microphone'], isMobile: phone, hasTouch: phone });
  const state = { deleteBodies: [], attachmentFailure: false };
  const world = meetingWorld({ finished: [] });
  await world.install(context);
  const mine = (sid) => sessions.find((s) => s.session_id === sid);
  await context.route('**/*', async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (url.origin !== ORIGIN || p.startsWith('/meetings-app.')) return route.fallback();
    const sid = url.searchParams.get('id') || url.searchParams.get('session_id') || '';
    const one = mine(sid);
    const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    if (p === '/api/meetings/authoring-choices' && authorChoices) return json(await authorChoices);
    if (p.endsWith('/sessions')) {
      const listed = many ? Array.from({ length: 6 }, (_, i) => sessions.map((s) => (i === 0 ? s : { ...s, session_id: `${s.session_id}-c${i}`, title: s.title ? `${s.title} ${i}` : s.title }))).flat() : sessions;
      const live = [...world.sessions.values()].filter((s) => s.status === 'preparing' || s.status === 'recording');
      const rows = [...live, ...listed];
      return json({ ok: true, sessions: rows, total: rows.length });
    }
    if (!one && !p.endsWith('/delete') && !p.endsWith('/transcript/segments')) return route.fallback();
    if (p.endsWith('/attachments') && state.attachmentFailure) return json({ ok: false, error: '합성 첨부 목록 오류' }, 503);
    if (p.endsWith('/audio')) return json({ ok: false, error: 'No audio' }, 404);
    if (p.endsWith('/session')) return json({ ok: true, session: one });
    if (p.endsWith('/inputs')) return json({ ok: true, memo_blocks: [], ...memoRead([]), ...readInfo({ session: one, participants: '' }) });
    const noDoc = ['demo-failed', 'demo-low', 'demo-idle'].includes(one?.session_id);
    if (p.endsWith('/versions')) return json(noDoc ? { ok: true, index: { current_version: null, versions: [] } } : { ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }] }] } });
    if ((p.endsWith('/html') || p.endsWith('/minutes')) && noDoc) return json({ ok: false, error: '작성된 회의록이 아직 없습니다.' }, 404);
    if (p.endsWith('/html')) return json({ ok: true, version: 1, html });
    if (p.endsWith('/minutes')) return json({ ok: true, version: 1, minutes: '# Demo' });
    if (p.endsWith('/chat')) return json({ ok: true, messages: [], stage: one.review_stage || 'idle' });
    if (p.endsWith('/transcript/segments')) return json({ ok: true, segments, count: segments.length, total: segments.length, next_offset: null });
    if (p.endsWith('/delete')) { state.deleteBodies.push(request.postDataJSON()); return json({ ok: true }); }
    return route.fallback();
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto(ORIGIN + '/');
  return { context, page, errors, state, world };
}

const box = (page, selector) => page.locator(selector).first().boundingBox();

async function smallTargets(page) {
  return page.evaluate(() => {
    const out = [];
    for (const el of document.querySelectorAll('button, select, input:not([type=range]):not([type=hidden]), textarea, [role=radio], summary')) {
      const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
      if (r.width === 0 || r.height === 0 || cs.visibility === 'hidden' || el.closest('.minutes-doc, [hidden]')) continue;
      if (r.height < 43.5 || r.width < 43.5) out.push(`${el.tagName} ${Math.round(r.width)}x${Math.round(r.height)} ${(el.getAttribute('aria-label') || el.textContent || el.id).trim().slice(0, 30)}`);
    }
    return out;
  });
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    {
      const { context, page, state } = await open(browser, { width: 390, height: 844 });
      state.attachmentFailure = true;
      await page.getByText('Demo done meeting', { exact: true }).first().click();
      const heading = page.locator('.minutes-doc h2').filter({ hasText: 'Example agenda' });
      await heading.waitFor();
      const styleOf = (locator) => locator.evaluate((el) => {
        const style = getComputedStyle(el);
        return { size: style.fontSize, weight: style.fontWeight, family: style.fontFamily };
      });
      const headingStyle = await styleOf(heading);
      assert.equal(headingStyle.size, '16px');
      assert.equal(headingStyle.weight, '650');
      assert.match(headingStyle.family, /Pretendard/);
      const materials = page.locator('[data-materials]');
      const photoStyle = await styleOf(materials.getByRole('heading', { name: '사진', exact: true }));
      assert.equal(photoStyle.size, '12px');
      assert.equal(photoStyle.weight, '500');
      const projectLabel = page.locator('dt').filter({ hasText: /^사업·과제$/ });
      assert.equal((await styleOf(projectLabel)).size, '12px');
      assert.equal(await projectLabel.evaluate((el) => getComputedStyle(el).whiteSpace), 'nowrap');

      const title = '첨부 파일 목록을 불러오지 못했습니다';
      const attachmentNotice = page.getByRole('status').filter({ hasText: title });
      await attachmentNotice.getByText('합성 첨부 목록 오류').waitFor();
      assert.equal(await materials.getByText('합성 첨부 목록 오류').count(), 0);
      state.attachmentFailure = false;
      await attachmentNotice.getByRole('button', { name: '다시 불러오기', exact: true }).click();
      await attachmentNotice.waitFor({ state: 'hidden' });
      await context.close();
    }

    // Phone: record, open a finished meeting. The pill must sit above the player, not on it.
    {
      const { context, page, errors } = await open(browser, { width: 390, height: 844 });
      await page.getByRole('button', { name: '새 회의' }).first().click();
      await page.getByRole('button', { name: '녹음 시작' }).click();
      await page.getByRole('region', { name: '선택한 회의 노트' }).getByText('녹음 중', { exact: true }).first().waitFor({ timeout: 10000 });
      await page.getByRole('button', { name: '목록으로' }).click();
      // While recording, the pill replaces the bottom new-meeting bar (rec-controls prototype).
      assert.equal(await page.getByRole('button', { name: '새 회의' }).first().isVisible(), false, 'the pill replaces the new-meeting bar');
      const pill = await page.getByRole('button', { name: /녹음 중.*돌아가기/ }).boundingBox();
      assert.ok(pill && pill.height >= 44 && pill.y + pill.height >= 800, 'pill sits at the bottom of the phone screen');
      assert.ok((await page.getByRole('button', { name: '일시정지' }).boundingBox()).width >= 44, 'pill pause is a 44px target');
      await page.getByText('Demo done meeting', { exact: true }).first().click();
      await page.getByRole('region', { name: '재생기' }).waitFor();
      await page.waitForTimeout(500);
      const player = await page.getByRole('region', { name: '재생기' }).boundingBox();
      const pill2 = await page.getByRole('button', { name: /녹음 중.*돌아가기/ }).boundingBox();
      assert.ok(pill2.y + pill2.height <= player.y + 0.5, `pill (${pill2.y + pill2.height}) must end above the player top (${player.y})`);
      assert.ok(pill2.height >= 44, 'pill is a 44px target');
      const small = await smallTargets(page);
      assert.deepEqual(small, [], 'review screen touch targets: ' + small.join('; '));
      assert.equal(errors.length, 0, errors.join('\n'));
      await context.close();
    }

    // Phone: the list keeps its scroll position and the opened row stays selected after a trip into a meeting.
    {
      const { context, page } = await open(browser, { width: 390, height: 844, many: true });
      await page.locator('aside[aria-label="회의 목록"] li button').first().waitFor();
      await page.evaluate(() => scrollTo(0, 400));
      await page.waitForTimeout(200);
      const before = await page.evaluate(() => scrollY);
      assert.ok(before >= 390, 'the list scrolled: ' + before);
      await page.locator('aside[aria-label="회의 목록"] li button').nth(9).click();
      await page.getByRole('button', { name: '목록으로' }).click();
      await page.waitForTimeout(400);
      const after = await page.evaluate(() => scrollY);
      assert.ok(Math.abs(after - before) <= 2, `list scroll kept: ${before} -> ${after}`);
      assert.equal(await page.locator('aside[aria-label="회의 목록"] li button[aria-current="true"]').count(), 1, 'the opened row stays selected');
      await context.close();
    }

    // Phone: no minutes yet (failed): one visible primary action in the page, not only inside the menu.
    {
      const { context, page } = await open(browser, { width: 390, height: 844 });
      await page.getByText('Demo failed meeting', { exact: true }).first().click();
      const make = page.locator('main').getByRole('button', { name: '다시 작성', exact: true });
      await make.waitFor();
      assert.equal(await make.count(), 1, 'exactly one visible 다시 작성');
      assert.ok((await make.boundingBox()).height >= 44);
      await context.close();
    }

    // The make-minutes button shows for a meeting nothing was ever made for, and not where another decision is pending.
    {
      const { context, page } = await open(browser, { width: 1440, height: 900 });
      await page.getByText('Demo idle meeting', { exact: true }).first().click();
      await page.locator('main').getByRole('button', { name: '회의록 만들기', exact: true }).waitFor();
      await page.getByText('Demo low transcript meeting', { exact: true }).first().click();
      await page.waitForFunction(() => document.querySelector('#note-title')?.value === 'Demo low transcript meeting');
      await page.waitForTimeout(800);
      assert.equal(await page.locator('main').getByRole('button', { name: /^(회의록 만들기|다시 작성)$/ }).count(), 0, 'no make button while the transcript decision is pending');
      await context.close();
    }

    // PC: trashed meeting says so in words and has one restore button; the chat-visible side hides 답하러 가기.
    {
      const { context, page } = await open(browser, { width: 1440, height: 900 });
      await page.getByText('Demo trashed meeting', { exact: true }).first().click();
      await page.getByText('휴지통에 있는 회의입니다', { exact: true }).waitFor();
      assert.equal(await page.getByRole('button', { name: '복원', exact: true }).count(), 1, 'one restore button');
      await page.getByText('Demo done meeting', { exact: true }).first().click();
      await page.getByRole('button', { name: '더 보기', exact: true }).first().waitFor();
      await context.close();
    }

    // Delete confirmation for an untitled meeting asks for the phrase, not the session id; the host contract still gets the stored title.
    {
      const { context, page, state } = await open(browser, { width: 1440, height: 900 });
      await page.locator('aside[aria-label="회의 목록"]').getByText('제목 없는 회의', { exact: true }).first().click();
      await page.getByRole('button', { name: '더 보기', exact: true }).first().click();
      await page.getByRole('menuitem', { name: '삭제' }).click();
      const menu = page.getByRole('menu');
      const menuText = await menu.innerText();
      assert.ok(menuText.includes('제목 없는 회의'), 'the phrase is shown');
      assert.equal(menuText.includes('demo-untitled'), false, 'the session id is not shown');
      const confirm = menu.getByRole('menuitem', { name: '길게 눌러 삭제', exact: true });
      await confirm.click();
      assert.equal(state.deleteBodies.length, 0, 'a short click does not delete');
      await confirm.focus();
      await page.keyboard.down('Space');
      const deletion = await page.waitForResponse((response) => response.url().endsWith('/api/meetings/delete'));
      await page.keyboard.up('Space');
      assert.equal(deletion.status(), 200);
      assert.equal(state.deleteBodies.length, 1);
      assert.equal(state.deleteBodies[0].session_id, 'demo-untitled');
      assert.equal(state.deleteBodies[0].confirm_title, '', 'host contract: the stored title is sent');
      await context.close();
    }

    {
      const choices = Promise.withResolvers();
      const { context, page } = await open(browser, { width: 1440, height: 900, authorChoices: choices.promise });
      await page.getByRole('button', { name: '새 회의' }).first().click();
      await page.locator('#note-title').waitFor();
      await page.getByRole('button', { name: '세부 설정', exact: true }).click();
      const dialog = page.getByRole('dialog');
      const text = await dialog.innerText();
      assert.equal(/한·영 병기/.test(text), false);
      assert.equal(await page.locator('#mtg-lang').count(), 0, 'no language row');
      const model = page.locator('#note-author-model');
      assert.deepEqual(await model.locator('option').allInnerTexts(), ['작성 AI 확인 중']);
      assert.equal(await model.getAttribute('title'), '');
      assert.doesNotMatch(text, /spark|opus|gemini|none/i);
      choices.resolve({
        ok: true, default: 'gemini', same_as_default: ['spark', 'opus'], voice: [], require_press: true,
        choices: [
          { id: 'gemini', name: '빠른 작성', sends_to: ['gemini'] },
          { id: 'none', name: '이번엔 AI 없이', sends_to: [] },
        ],
      });
      await model.locator('option[value="none"]').waitFor({ state: 'attached' });
      assert.deepEqual(await model.locator('option').allInnerTexts(), ['빠른 작성 · 외부 전송', '이번엔 AI 없이']);
      assert.equal(await model.inputValue(), 'gemini');
      assert.equal(await model.getAttribute('title'), '빠른 작성');
      assert.doesNotMatch(await dialog.innerText(), /spark|opus|gemini|none/i, 'model ids stay out of the visible text');
      await page.keyboard.press('Escape');
      await page.getByRole('textbox', { name: '새 메모 블록', exact: true }).fill('first memo line');
      await page.getByText('1개', { exact: true }).waitFor();
      await context.close();
    }
    console.log('Phase 3 polish browser checks passed: pill stacking, touch targets, primary action, trash notice, delete phrase, plain labels.');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });

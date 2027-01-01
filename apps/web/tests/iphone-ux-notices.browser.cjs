const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld } = require('./meeting-world.cjs');

const INTERNAL = ['</content>', '<content', 'stdout', 'returncode', '종료코드', 'HTTP 429', 'quota', '/home/demo', '/srv/demo', 'Permission denied', '작업 식별자'];

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  const errors = [];
  try {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
    const page = await context.newPage();
    page.on('pageerror', (e) => errors.push(e.message));
    const world = meetingWorld({ finished: ['Example phone meeting', 'Example first draft'] });
    const [sid, firstSid] = world.sessions.keys();
    Object.assign(world.sessions.get(firstSid), {
      minutes_current_version: null, review_stage: 'failed', transcribe_status: 'completed',
    });
    const session = world.sessions.get(sid);
    Object.assign(session, {
      minutes_current_version: 2,
      review_stage: 'review_pending',
      duration_seconds: 600,
      recording_issues: [{ kind: 'audio_gap', label: '음성 빠짐', detail: '00:00:10–00:00:20 구간', ranges: [[10, 20]] }],
      queue: { phase: 'minutes', stage: 'authoring', job_id: 'minutes_synth' },
    });
    let stage = 'authoring';
    let failed = false;
    let sent = false;
    await world.install(context);
    await context.route('**/api/meetings/**', async (route) => {
      const { pathname: p, searchParams } = new URL(route.request().url());
      const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
      if ((searchParams.get('id') ?? searchParams.get('session_id')) === firstSid) {
        if (p.endsWith('/recovery/status')) return json({
          ok: true, session_id: firstSid, phase: 'minutes_failed', action: 'retry_rewrite', target_version: null,
          fail_code: 'unknown', fail_cause: '작업이 끝나지 못했습니다.',
          action_detail: '작업이 끝나지 못했습니다. 전사는 저장돼 있습니다. 「다시 작성」을 누르면 전사를 그대로 씁니다.',
        });
        if (p.endsWith('/chat')) return json({ ok: true, messages: [
          { id: 'old', role: 'system', kind: 'error', text: '수정 실패: EACCES /tmp/합성 회의/녹음.webm' },
          { id: 'new', role: 'system', kind: 'error', text: '수정 실패: /Users/가상/자료/안건.wav' },
        ] });
        if (/\/(minutes|html|versions)$/.test(p)) return json({ ok: false, error: '작성된 회의록이 아직 없습니다.' }, 404);
        return world.http(route);
      }
      if (p.endsWith('/html')) return json({ ok: true, version: 2, html: '<p>이전 판본 결정문</p>' });
      if (p.endsWith('/minutes')) return json({ ok: true, version: 2, minutes: '이전 판본 결정문' });
      if (route.request().method() === 'POST' && p.endsWith('/revise')) {
        sent = true;
        stage = 'authoring';
        setTimeout(() => { stage = 'failed'; failed = true; }, 100);
        return json({ ok: true, job_id: 'minutes_synth', stage, session_id: sid }, 202);
      }
      if (p.endsWith('/job')) {
        return json({ ok: true, job: {
          job_id: 'minutes_synth', session_id: sid, phase: 'minutes', stage,
          request: { kind: 'revise', base_version: 2 },
          error: '작성 실행 실패 (returncode=1): HTTP 429 quota at /home/demo',
          result: { progress_text: '</content>\nbash completed' },
          fail_cause: '사용 한도에 걸렸습니다.', fail_hint: '잠시 뒤 다시 작성을 누르세요.',
        } });
      }
      if (p.endsWith('/session')) {
        return json({ ok: true, session: { ...session, queue: stage === 'authoring' ? { ...session.queue, stage } : undefined } });
      }
      if (p.endsWith('/recovery/status')) {
        if (!failed) return json({ ok: true, session_id: sid, phase: 'idle', reason_code: 'idle', action: 'none', action_detail: '' });
        if (sent) return json({ ok: true, session_id: sid,
          phase: 'minutes_failed', reason_code: 'author_failed', recoverability: 'user',
          action: 'revise', job_id: 'minutes_synth', target_version: 2,
          action_detail: '기존 회의록 v2은 그대로 보존돼 있습니다. 사용 한도에 걸렸습니다. 잠시 뒤 다시 작성을 누르세요. 수정 대화에서 같은 요청을 다시 보내 주세요.',
          fail_code: 'quota', fail_cause: '사용 한도에 걸렸습니다.', fail_hint: '잠시 뒤 다시 작성을 누르세요.',
          fail_detail: '사용 한도에 걸렸습니다. 잠시 뒤 다시 작성을 누르세요.',
        });
        return json({ ok: true, session_id: sid,
          phase: 'minutes_failed', reason_code: 'author_failed', recoverability: 'user',
          action: 'revise', job_id: 'minutes_synth', target_version: 2,
          action_detail: '기존 회의록 v2은 그대로 보존돼 있습니다. </content> 작업을 다시 보내 주세요.',
          fail_code: 'unknown', fail_cause: '작업이 끝나지 못했습니다.',
          fail_hint: '다시 시도해 주세요.',
          fail_detail: '스킬 산출 파일 없음 — stdout /home/demo </content>',
        });
      }
      if (p.endsWith('/chat')) {
        return json({ ok: true, messages: [
          { id: 'm1', ts: '2026-10-20T10:00:00+09:00', role: 'system', kind: 'error',
            text: sent ? '수정 실패: Permission denied at /srv/demo/folder/audio.webm'
              : '스킬 산출 파일 없음 — stdout /home/demo </content>', job_id: 'minutes_synth' },
          ...(sent ? [{ id: 'm2', ts: '2026-10-20T10:00:01+09:00', role: 'user', kind: 'revise_request',
            text: '합성 문장 수정' }] : []),
        ] });
      }
      if (p.endsWith('/versions')) return json({ ok: false, error: '회의록 판본을 읽지 못했습니다' }, 500);
      return world.http(route);
    });
    await page.goto('https://realminute.example/');
    await page.getByText('Example phone meeting').first().click();
    const progress = page.locator('section[data-notice="progress"]').first();
    await progress.waitFor({ timeout: 10000 });
    const progressText = await progress.innerText();
    assert.match(progressText, /[가-힣]/, 'progress has a Korean step summary');
    for (const term of INTERNAL) assert.ok(!progressText.includes(term), `no ${term} in progress card`);
    const allNoticeText = (await page.locator('section[data-notice]').allInnerTexts()).join('\n');
    for (const term of INTERNAL) assert.ok(!allNoticeText.includes(term), `no ${term} in notice cards`);

    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    assert.equal(overflow, 0, `no horizontal overflow at 390px (excess ${overflow}px)`);

    const more = page.getByRole('button', { name: /그 밖의 알림 \d+건 보기/ });
    await more.waitFor({ timeout: 5000 });
    await more.click();
    const box = await page.locator('[data-radix-popper-content-wrapper]').boundingBox();
    assert.ok(box, 'more-notices popover is visible');
    assert.ok(box.x >= 0 && box.x + box.width <= 390, `popover stays in viewport: ${JSON.stringify(box)}`);
    await page.keyboard.press('Escape');

    const cancel = page.getByRole('button', { name: '작업 취소' });
    await cancel.waitFor({ timeout: 5000 });
    const cancelBox = await cancel.first().boundingBox();
    assert.ok(cancelBox && cancelBox.height >= 44, `cancel button hit area >= 44px: ${JSON.stringify(cancelBox)}`);

    stage = 'failed';
    failed = true;
    await page.reload();
    const danger = page.locator('section[data-notice="danger"]').first();
    await danger.waitFor({ timeout: 10000 });
    const first = page.locator('section[data-notice]').first();
    assert.equal(await first.getAttribute('data-notice'), 'danger', 'failure card leads the notice stack');
    assert.equal(await first.locator('[role="alert"]').count(), 1, 'failure is announced as an alert');
    const cardText = await first.innerText();
    assert.match(cardText, /작업이 끝나지 못했습니다/);
    assert.match(cardText, /다시/);
    for (const term of INTERNAL) assert.ok(!cardText.includes(term), `no ${term} in failure card`);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), 0, 'no overflow on failure');

    stage = 'review_pending';
    failed = false;
    await page.getByRole('radio', { name: '대화' }).click();
    const input = page.locator('#ws-chat-input-past');
    await input.waitFor({ timeout: 5000 });
    await input.fill('합성 문장 수정');
    await page.getByRole('button', { name: '보내기', exact: true }).click();
    const chatPane = page.locator('aside:has(#ws-chat-input-past)');
    await chatPane.getByText(/수정 대화에서 같은 요청을 다시 보내 주세요/).waitFor({ timeout: 10000 });
    const chatText = await chatPane.innerText();
    assert.match(chatText, /한도/);
    assert.match(chatText, /보존/);
    assert.match(chatText, /다시/);
    for (const term of INTERNAL) assert.ok(!chatText.includes(term), `no ${term} in chat pane`);
    await page.getByRole('radio', { name: '회의록' }).click();
    const failedCard = page.locator('section[data-notice="danger"]').first();
    await failedCard.waitFor({ timeout: 5000 });
    const failCardText = await failedCard.innerText();
    assert.match(failCardText, /보존/);
    assert.match(failCardText, /다시/);
    await page.getByText('이전 판본 결정문', { exact: true }).waitFor({ timeout: 5000 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), 0, 'no overflow after chat failure');

    await page.goto(`https://realminute.example/#past-${firstSid}`);
    await page.getByRole('radio', { name: '회의록' }).click();
    await page.getByRole('button', { name: /다시 작성/ }).first().waitFor({ timeout: 5000 });
    await page.getByRole('button', { name: /작업 기록/ }).click();
    const log = page.locator('[data-radix-popper-content-wrapper] ol');
    await log.waitFor({ timeout: 5000 });
    assert.equal(await log.locator('li').count(), 2);
    const logText = await log.innerText();
    await page.keyboard.press('Escape');
    await page.getByRole('radio', { name: '대화' }).click();
    const hint = page.locator('aside [role="status"]').filter({ hasText: '작업이 끝나지 못했습니다' });
    await hint.waitFor({ timeout: 5000 });
    const firstText = await hint.innerText();
    assert.equal(await input.count(), 0);
    assert.doesNotMatch(logText, /EACCES|\/tmp\/|\/Users\/|합성 회의|가상|녹음\.webm|안건\.wav/);
    assert.match(firstText, /전사는 저장.*다시 작성.*전사를 그대로/);
    assert.doesNotMatch(firstText, /기존 회의록|수정 대화|같은 요청/);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ iphoneUxNotices: 'passed', overflow, popover: box, cancel: cancelBox }));
    await context.close();
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });

const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const questions = [
  { id: 'q1', question: '예제 검토 일정은 언제인가요?', suggested_answer: '예제 초안은 월요일입니다. 참석 가능한 시간을 확인하고 예제 안건과 제출용 자료도 함께 검토하겠습니다.' },
  { id: 'q2', question: 'Example handoff owner?', options: ['Example Reviewer', 'Example Recorder'] },
];

(async () => {
  const browser = await chromium.launch({ args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext({ viewport: { width: 393, height: 850 }, hasTouch: true });
    const world = meetingWorld({ finished: ['Example completed questions', 'Example unrelated meeting'] });
    const session = world.sessions.get('example-finished-1');
    Object.assign(session, {
      review_stage: 'review_pending', minutes_current_version: 2, pending_questions_version: 2, pending_questions: questions,
    });
    Object.assign(world.sessions.get('example-finished-2'), { review_stage: 'review_pending', minutes_current_version: 2 });
    await world.install(context);
    const requests = [];
    let reportUnrelatedJob = false;
    await context.route('**/api/meetings/revise', (route) => {
      requests.push(route.request().postDataJSON());
      if (requests.length === 1) {
        reportUnrelatedJob = true;
        return route.fulfill({ status: 500, json: { ok: false, error: 'Example retry' } });
      }
      if (requests.length === 2) {
        session.review_stage = 'authoring';
        return route.fulfill({ status: 202, json: { ok: true, job_id: 'example-worker-rejected' } });
      }
      session.review_stage = 'authoring';
      return route.fulfill({ status: 202, json: { ok: true, job_id: 'example-review-answers' } });
    });
    await context.route('**/api/meetings/recovery/status?**', (route) => {
      if (!reportUnrelatedJob) return route.fallback();
      reportUnrelatedJob = false;
      return route.fulfill({ json: { ok: true, reason_code: 'active_job', job_id: 'example-peer-job' } });
    });
    await context.route('**/api/meetings/job?job_id=example-peer-job', (route) => route.fulfill({
      json: { ok: true, job: { session_id: session.session_id, request: { kind: 'revise', base_version: 2, request_text: 'Example other request' } } },
    }));
    await context.route('**/api/meetings/job?job_id=example-worker-rejected', (route) => {
      session.review_stage = 'review_pending';
      return route.fulfill({ json: { ok: true, job: {
        session_id: session.session_id, job_id: 'example-worker-rejected', stage: 'failed', error: 'Example worker rejected',
      } } });
    });
    await context.route('**/api/meetings/minutes/html?**', (route) => {
      const params = new URL(route.request().url()).searchParams;
      const version = params.get('version') === 'current'
        ? world.sessions.get(params.get('session_id')).minutes_current_version : Number(params.get('version'));
      return route.fulfill({ json: { ok: true, version, html: '<h1>Example completed document</h1>' } });
    });
    await context.route('**/api/meetings/minutes/versions?**', (route) => route.fulfill({
      json: { ok: true, index: { current_version: 2, versions: [{ version: 1 }, { version: 2 }] } },
    }));
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    const current = `${ORIGIN}/#past-${session.session_id}`;
    await page.goto(current);
    const openChat = () => page.getByRole('radio', { name: /^대화/ }).first().press('Space');
    await openChat();
    const first = page.getByRole('textbox', { name: questions[0].question, exact: true });
    const second = page.getByRole('textbox', { name: /Example handoff owner\?.*Example Reviewer.*Example Recorder/ });
    await first.waitFor();
    await page.reload();
    await openChat();
    await first.waitFor();
    const version = page.getByRole('button', { name: '볼 판본 선택', exact: true });
    await version.press('Enter');
    await page.getByRole('menuitem', { name: /^v1/ }).press('Enter');
    await first.waitFor({ state: 'hidden' });
    await version.press('Enter');
    await page.getByRole('menuitem', { name: /^v2/ }).press('Enter');
    await first.waitFor();
    assert.equal(await first.getAttribute('placeholder'), questions[0].suggested_answer);
    assert.equal(await first.inputValue(), '');
    await page.addStyleTag({ content: 'textarea { field-sizing: fixed !important }' });
    assert.ok(await first.evaluate(el => el.clientHeight > 44));
    const placeholderColor = () => first.evaluate(el => getComputedStyle(el, '::placeholder').color);
    const initialColor = await placeholderColor();
    assert.notEqual(initialColor, 'rgba(0, 0, 0, 0)');
    await first.focus();
    assert.equal(await placeholderColor(), 'rgba(0, 0, 0, 0)');
    await second.focus();
    assert.equal(await placeholderColor(), initialColor);
    assert.equal(await second.inputValue(), '');
    assert.equal(requests.length, 0);
    const send = page.getByRole('button', { name: '보내기', exact: true });
    await first.fill('   ');
    assert.equal(await send.isEnabled(), false);
    await first.fill('');
    await second.fill('Example Reviewer');
    await send.click();
    await page.getByText(/수정 요청을 보내지 못했습니다/).waitFor();
    assert.equal(requests[0].question_answers[0].answer, questions[0].suggested_answer);
    assert.equal(await first.inputValue(), '');
    assert.equal(await second.inputValue(), 'Example Reviewer');
    await first.fill('예제 확정 일정은 화요일입니다.');
    assert.equal(await first.inputValue(), '예제 확정 일정은 화요일입니다.');
    assert.equal(await second.inputValue(), 'Example Reviewer');

    await Promise.all([
      page.waitForResponse(response => new URL(response.url()).searchParams.get('job_id') === 'example-worker-rejected'),
      send.click(),
    ]);
    await first.waitFor();
    assert.equal(await first.inputValue(), '예제 확정 일정은 화요일입니다.');
    assert.equal(await second.inputValue(), 'Example Reviewer');

    await send.evaluate((button) => { button.click(); button.click(); });
    await first.waitFor({ state: 'hidden' });
    assert.equal(requests.length, 3);
    assert.deepEqual(requests[2], {
      session_id: session.session_id, base_version: 2,
      question_answers: [
        { id: 'q1', question: questions[0].question, answer: '예제 확정 일정은 화요일입니다.' },
        { id: 'q2', question: questions[1].question, answer: 'Example Reviewer' },
      ],
    });
    Object.assign(session, { review_stage: 'review_pending', minutes_current_version: 3 });
    await page.reload();
    await openChat();
    await first.waitFor({ state: 'hidden' });
    await page.goto(`${ORIGIN}/#past-example-finished-2`);
    await page.reload();
    await openChat();
    await first.waitFor({ state: 'hidden' });
    await second.waitFor({ state: 'hidden' });
    console.log('PASS completed question suggestions, editing, retry, scope and single submission');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });

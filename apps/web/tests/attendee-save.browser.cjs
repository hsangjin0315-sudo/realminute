const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const path = require('node:path');
const { createInterface } = require('node:readline');
const { chromium } = require('playwright');

const repo = path.resolve(__dirname, '../../..');
const explicitRoster = 'Demo team: First editor';
const peerRoster = 'Demo team: Peer editor';
const pendingRoster = 'Demo team: Pending editor';

async function checkAttendeeSave(browser, origin, sid) {
  const peer = await browser.newContext({ baseURL: origin, extraHTTPHeaders: { 'X-Synthetic-Editor': 'peer' } });
  peer.setDefaultTimeout(10_000);
  const api = '/api/meetings/';
  const sessionId = encodeURIComponent(sid);
  async function get(route) {
    const response = await peer.request.get(api + route);
    assert.equal(response.status(), 200, route);
    return response.json();
  }
  const minutes = () => get('minutes?version=current&session_id=' + sessionId);
  const inputs = () => get('inputs?part=info&session_id=' + sessionId);
  async function writeRoster(text) {
    const { session } = await get('session?id=' + sessionId);
    const { info } = await inputs();
    const { token, value } = info.participants;
    const response = await peer.request.post(api + 'memo', {
      headers: { 'X-Meeting-Revision': session.note_revision, 'X-Requested-With': 'XMLHttpRequest' },
      data: { session_id: sid, info_cas: { participants: {
        base: token, value: { ...value, text }, write: crypto.randomUUID(),
      } } },
    });
    assert.equal(response.status(), 200);
    assert.equal((await response.json()).info_results.participants.status, 'ok');
  }

  const initial = await minutes();
  assert.equal(initial.version, 1);
  assert.equal(initial.info.participants_text, '테스트 기관: 홍길동 본부장');
  await writeRoster(explicitRoster);
  const explicit = await minutes();
  assert.equal(explicit.info.participants_text, explicitRoster);
  assert.equal(explicit.minutes, initial.minutes);

  const page = await browser.newPage({ baseURL: origin, viewport: { width: 390, height: 900 } });
  page.setDefaultTimeout(10_000);
  await page.goto('/#past-' + sessionId);
  await page.getByRole('button', { name: '편집', exact: true }).click();
  const attendees = page.getByRole('textbox', { name: '참석자', exact: true });
  await attendees.waitFor();
  assert.equal(await attendees.inputValue(), explicitRoster);
  const save = page.getByRole('button', { name: '저장', exact: true });
  await page.evaluate(() => document.fonts.ready);
  assert.equal(await page.evaluate(() => window.scrollX), 0, 'initial horizontal scroll');
  const box = await save.boundingBox();
  assert.ok(box && box.width > 0 && box.x >= 0 && box.x + box.width <= 390 && box.y >= 0 && box.y + box.height <= 900,
    '저장 button must fit the initial 390px viewport: ' + JSON.stringify(box));

  console.log('390px save bounds', JSON.stringify(box));

  async function clickSave() {
    const [response] = await Promise.all([
      page.waitForResponse(r => r.url() === origin + api + 'minutes/edit' && r.request().method() === 'POST'),
      save.click(),
    ]);
    return response;
  }

  await attendees.fill(pendingRoster);
  await writeRoster(peerRoster);
  const failed = await clickSave();
  assert.equal(failed.status(), 409);
  const conflict = await failed.json();
  assert.equal(failed.request().postDataJSON().base_version, initial.version);
  assert.equal(failed.request().postDataJSON().info_base.participants_text, explicitRoster);
  assert.equal(conflict.current_version, initial.version);
  assert.equal(conflict.block, 'info-changed', 'same-version conflict must identify the meeting info change');
  assert.equal(conflict.field, 'participants_text');
  assert.equal(conflict.current_info.participants_text, peerRoster);
  const preserved = await minutes();
  assert.equal(preserved.version, initial.version);
  assert.equal(preserved.minutes, initial.minutes);
  assert.equal(preserved.info.participants_text, peerRoster);

  const apply = page.getByRole('button', { name: '이 정보를 편집에 적용', exact: true });
  await apply.waitFor();
  const message = page.getByText(/참석자 칸의 편집 기준과 현재 저장된 값이 다릅니다/);
  assert.ok(await message.isVisible());
  assert.doesNotMatch(await page.locator('body').innerText(), /그 사이 새 판본/);
  assert.ok(await apply.isEnabled());
  assert.equal(await attendees.inputValue(), peerRoster);
  await apply.click();
  assert.equal(await attendees.inputValue(), pendingRoster);
  assert.equal((await inputs()).info.participants.value.text, peerRoster);
  assert.ok(await save.isEnabled());

  const saved = await clickSave();
  assert.equal(saved.status(), 200);
  assert.equal((await saved.json()).version, initial.version + 1);
  const stored = await minutes();
  assert.equal(stored.version, initial.version + 1);
  assert.equal(stored.info.participants_text, pendingRoster);
  assert.equal((await inputs()).info.participants.value.text, pendingRoster);
  assert.ok(stored.minutes.split('\n').some(line => line.trim() === '- ' + pendingRoster));
  console.log('PASS 390px save, same-version attendee conflict, peer roster preserved, recovered roster persisted');
}

async function main() {
  const directory = mkdtempSync(path.join(tmpdir(), 'minutes-editor-'));
  const host = spawn('python3', [path.join(repo, 'server/tests/minutes_editor_browser_host.py'), directory], {
    env: { PATH: process.env.PATH, HOME: directory, XDG_DATA_HOME: directory, PYTHONPATH: path.join(repo, 'server/src'),
      PYTHONDONTWRITEBYTECODE: '1', MINUTES_PRETRANSCRIBE: '0', LANG: 'C.UTF-8' },
    stdio: ['pipe', 'pipe', 'ignore'],
  });
  const lines = createInterface({ input: host.stdout });
  const exited = once(host, 'close');
  let browser;
  try {
    const [line] = await Promise.race([
      once(lines, 'line', { signal: AbortSignal.timeout(15_000) }),
      exited.then(([code]) => { throw new Error('Minutes editor host exited before startup: ' + code); }),
    ]);
    const { port, sid } = JSON.parse(line);
    console.log('Owned minutes host PID', host.pid, 'port', port);
    browser = await chromium.launch();
    await checkAttendeeSave(browser, 'http://127.0.0.1:' + port, sid);
  } finally {
    try {
      await browser?.close();
    } finally {
      host.stdin.end();
      const deadline = setTimeout(() => host.kill('SIGKILL'), 5000);
      try {
        const [code, signal] = await exited;
        console.log('Owned minutes host PID', host.pid, 'exit', code, 'signal', signal);
        assert.equal(code, 0, 'Minutes editor host must exit cleanly');
      } finally {
        clearTimeout(deadline);
        lines.close();
        rmSync(directory, { recursive: true, force: true });
      }
    }
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });

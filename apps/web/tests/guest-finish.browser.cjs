const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { mkdtempSync, readFileSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join, resolve } = require('node:path');
const { chromium } = require('playwright');

const repo = resolve(__dirname, '../../..');
const PASSWORD = 'SyntheticStrongPassword1!';

async function startServer(home) {
  const data = join(home, 'data');
  const child = spawn('python3', ['-m', 'realminute.teamserver', '--port', '0'], {
    cwd: repo,
    env: {
      PATH: process.env.PATH, HOME: home, PYTHONPATH: join(repo, 'server/src'), PYTHONUNBUFFERED: '1',
      REALMINUTE_AUTH_MODE: 'local', REALMINUTE_ALLOW_WEB_SETUP: '1',
      REALMINUTE_DATA_DIR: data, MINUTES_RECORDINGS_DIR: data,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let out = '';
  let errors = '';
  child.stderr.on('data', (chunk) => { errors += chunk; });
  const ready = await new Promise((done, fail) => {
    child.stdout.on('data', (chunk) => {
      out += chunk;
      const written = out.includes('One-time setup link written to ');
      const port = out.match(/http:\/\/127\.0\.0\.1:(\d+)\//);
      if (!written || !port) return;
      const setup = readFileSync(join(data, '_auth', 'setup-link.txt'), 'utf8').match(/\/setup#token=(\S+)/);
      if (!setup) fail(new Error('the setup link file has no token'));
      else if (out.includes(setup[1])) fail(new Error('the setup token reached the server output'));
      else done({ setup: setup[1], origin: `http://127.0.0.1:${port[1]}` });
    });
    child.on('exit', () => fail(new Error(`team server stopped: ${errors}`)));
  });
  return { child, ...ready };
}

const submit = (page, name) => page.getByRole('button', { name, exact: true }).click();

(async () => {
  const home = mkdtempSync(join(tmpdir(), 'rm-guest-'));
  let server;
  let browser;
  try {
    server = await startServer(home);
    const { origin } = server;
    browser = await chromium.launch({ args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
    const admin = await (await browser.newContext()).newPage();
    await admin.goto(`${origin}/setup#token=${server.setup}`);
    await admin.getByLabel('관리자 이메일').fill('admin@example.com');
    await admin.getByLabel('표시 이름').fill('Admin');
    await admin.getByLabel('새 비밀번호').fill(PASSWORD);
    await submit(admin, '관리자 만들기');
    await admin.getByText('첫 관리자 계정이 만들어졌습니다.').waitFor();
    await admin.goto(`${origin}/login`);
    await admin.getByLabel('이메일').fill('admin@example.com');
    await admin.getByLabel('비밀번호', { exact: true }).fill(PASSWORD);
    await submit(admin, '로그인');
    await admin.getByRole('button', { name: '계정 메뉴' }).waitFor();
    const invite = await admin.evaluate(async () => {
      const { csrf } = await (await fetch('/auth/session')).json();
      return (await fetch('/auth/invites', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: JSON.stringify({ groups: ['guest'] }),
      })).json();
    });

    for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
      const guest = await (await browser.newContext({ viewport, permissions: ['microphone'] })).newPage();
      const email = `guest${viewport.width}@example.com`;
      if (viewport.width === 1280) {
        await guest.goto(`${origin}${invite.link}`);
      } else {
        const again = await admin.evaluate(async () => {
          const { csrf } = await (await fetch('/auth/session')).json();
          return (await fetch('/auth/invites', {
            method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
            body: JSON.stringify({ groups: ['guest'] }),
          })).json();
        });
        await guest.goto(`${origin}${again.link}`);
      }
      await guest.getByLabel('이메일').fill(email);
      await guest.getByLabel('표시 이름').fill('Guest');
      await guest.getByLabel('새 비밀번호').fill(PASSWORD);
      await submit(guest, '가입하기');
      await guest.getByText('가입이 완료되었습니다.').waitFor();
      await guest.goto(`${origin}/login`);
      await guest.getByLabel('이메일').fill(email);
      await guest.getByLabel('비밀번호', { exact: true }).fill(PASSWORD);
      await submit(guest, '로그인');
      await guest.getByRole('button', { name: '계정 메뉴' }).waitFor();
      if (viewport.width < 1024) await guest.getByRole('button', { name: '새 회의' }).first().click();
      await guest.getByRole('button', { name: '녹음 시작 · 외부 전송', exact: true }).click();
      const finish = guest.getByRole('button', { name: '마치기', exact: true });
      const hidden = guest.getByText('게스트 계정은 회의 내용을 볼 수 없습니다.', { exact: false });
      const failed = guest.getByText('회의를 불러오지 못했습니다');
      await finish.waitFor({ timeout: 20000 });
      await hidden.waitFor();
      assert.equal(await failed.count(), 0);
      const own = guest.url();
      await guest.evaluate(() => { location.hash = 'past-20200101_000000_meeting'; });
      await finish.waitFor({ state: 'detached' });
      assert.equal(await guest.getByRole('button', { name: '녹음 취소' }).count(), 0);
      await guest.goto(own);
      await finish.click({ timeout: 20000 });
      const stopped = guest.waitForResponse((r) => r.url().endsWith('/api/meetings/stop'), { timeout: 30000 });
      await guest.getByRole('dialog').getByRole('button', { name: /마치/ }).last().click();
      assert.equal((await stopped).status(), 200);
      await hidden.waitFor();
      await guest.waitForTimeout(2000);
      assert.equal(await failed.count(), 0);
      assert.equal(await guest.getByText('녹음 중 ·', { exact: false }).count(), 0);
    }
  } finally {
    await browser?.close();
    server?.child.kill('SIGINT');
    rmSync(home, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exit(1); });

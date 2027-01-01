const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { existsSync, mkdtempSync, readFileSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join, resolve } = require('node:path');
const { chromium } = require('playwright');

const repo = resolve(__dirname, '../../..');
const PASSWORD = 'SyntheticStrongPassword1!';
const NEW_PASSWORD = 'SyntheticStrongPassword2!';
const SIZES = { phone: { width: 390, height: 844 }, desktop: { width: 1280, height: 800 } };

const CATCH_MAIL = `
import os, sys
from realminute import teamserver

def keep(mail, to, token):
    with open(os.environ["TEST_MAILBOX"], "a", encoding="utf-8") as box:
        box.write(f"{to} /reset#token={token}\\n")

teamserver._send_reset_mail = keep
sys.exit(teamserver.main(["--port", "0"]))
`;

async function startServer(home) {
  const data = join(home, 'data');
  const mailbox = join(home, 'mailbox');
  const child = spawn('python3', ['-c', CATCH_MAIL], {
    cwd: repo,
    env: {
      PATH: process.env.PATH, HOME: home, PYTHONPATH: join(repo, 'server/src'), PYTHONUNBUFFERED: '1',
      REALMINUTE_AUTH_MODE: 'local', REALMINUTE_ALLOW_WEB_SETUP: '1',
      REALMINUTE_SMTP_HOST: 'mail.example.com', REALMINUTE_MAIL_FROM: 'no-reply@example.com',
      REALMINUTE_PUBLIC_URL: 'https://minutes.example.com', TEST_MAILBOX: mailbox,
      REALMINUTE_DATA_DIR: data, MINUTES_RECORDINGS_DIR: data,
      REALMINUTE_WEB_DIR: process.env.RM_WEB_DIST ?? join(repo, 'apps/web/dist'),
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
  return { child, mailbox, ...ready };
}

async function mailedLink(mailbox, email, count) {
  for (let tries = 0; tries < 100; tries += 1) {
    const mails = existsSync(mailbox) ? readFileSync(mailbox, 'utf8').split('\n').filter((line) => line.startsWith(`${email} `)) : [];
    if (mails.length === count) return mails.at(-1).split(' ')[1];
    await new Promise((done) => setTimeout(done, 50));
  }
  throw new Error(`no mail number ${count} for ${email}`);
}

async function askForReset(page, origin, email) {
  await page.goto(`${origin}/login`);
  await page.getByRole('link', { name: '비밀번호를 잊었나요?' }).click();
  await page.getByLabel('이메일').fill(email);
  await submit(page, '링크 보내기');
  await page.getByText('가입된 이메일이면 재설정 링크를 보냈습니다.').waitFor();
}

const submit = (page, name) => page.getByRole('button', { name, exact: true }).click();

async function signIn(page, origin, email, password, next = '') {
  await page.goto(`${origin}/login${next}`);
  await page.getByLabel('이메일').fill(email);
  await page.getByLabel('비밀번호', { exact: true }).fill(password);
  await submit(page, '로그인');
}

const adminPost = (page, path, body) => page.evaluate(async ([path, body]) => {
  const { csrf } = await (await fetch('/auth/session')).json();
  return (await fetch(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, body: JSON.stringify(body),
  })).json();
}, [path, body]);

async function shoot(browser, origin, folder, screens) {
  for (const [device, viewport] of Object.entries(SIZES)) {
    for (const colorScheme of ['light', 'dark']) {
      const context = await browser.newContext({ viewport, colorScheme });
      const page = await context.newPage();
      for (const screen of screens) {
        await page.goto(`${origin}/${screen}`);
        await page.getByRole('heading', { level: 1 }).waitFor();
        await page.evaluate(() => document.fonts.ready);
        await page.screenshot({ path: join(folder, `${screen.split('#')[0]}-${device}-${colorScheme}.png`), fullPage: true });
      }
      await context.close();
    }
  }
}

async function assertPhoneFits(page) {
  const layout = await page.evaluate(() => ({
    overflow: document.documentElement.scrollWidth - window.innerWidth,
    small: [...document.querySelectorAll('input, button, a')]
      .filter((el) => el.getBoundingClientRect().height < 44 && el.getAttribute('role') !== 'switch')
      .map((el) => el.outerHTML.slice(0, 80)),
    switchSize: document.querySelector('[role="switch"]').getBoundingClientRect().height,
  }));
  assert.deepEqual(layout, { overflow: 0, small: [], switchSize: 44 });
}

async function recoverRecordingWithoutProfile(browser, origin) {
  const context = await browser.newContext({ serviceWorkers: 'block' });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    await context.addInitScript(() => {
      navigator.mediaDevices.getUserMedia = async () => {
        const audio = new AudioContext();
        const tone = audio.createOscillator();
        const output = audio.createMediaStreamDestination();
        tone.connect(output);
        tone.start();
        return output.stream;
      };
    });
    const stored = async (store, count) => {
      const deadline = Date.now() + 12000;
      let rows;
      do {
        rows = await page.evaluate((store) => new Promise((resolve, reject) => {
          const db = indexedDB.open('enp-minute-outbox', 1);
          db.onerror = () => reject(db.error);
          db.onsuccess = () => {
            const tx = db.result.transaction(store);
            const request = tx.objectStore(store).getAll();
            tx.oncomplete = () => {
              db.result.close();
              resolve(request.result.map(({ key, sid, seq, step }) => ({ key, sid, seq, step })));
            };
            tx.onerror = () => reject(tx.error);
          };
        }), store);
        if (rows.length === count) return rows;
        await page.waitForTimeout(100);
      } while (Date.now() < deadline);
      assert.equal(rows.length, count, `stored ${store}: ${JSON.stringify(rows)}`);
    };
    const profile = '**/api/meetings/device-profile';
    const chunk = '**/api/meetings/chunk**';
    const discard = '**/api/meetings/discard';
    const record = page.locator('[data-record-start]');
    const signInAs = async (email) => {
      await context.clearCookies();
      await signIn(page, origin, email, PASSWORD, '?next=%2Fmeetings');
      await page.waitForURL(`${origin}/meetings`);
    };
    const sent = [];
    const watch = (request) => {
      const name = new URL(request.url()).pathname.split('/').at(-1);
      if (request.method() === 'POST' && ['chunk', 'stop', 'discard'].includes(name)) sent.push(name);
    };
    await context.route(profile, (route) => route.fulfill({ status: 503, json: { ok: false } }));
    await context.route(chunk, (route) => route.abort());
    await signInAs('admin@example.com');
    await record.click();
    const chunks = await stored('chunks', 3);
    const recording = await stored('jobs', 1);
    page.on('dialog', (dialog) => dialog.accept());
    await page.goto('about:blank');
    await context.unroute(chunk);
    await context.unroute(profile);
    page.on('request', watch);
    await signInAs('member@example.com');
    await record.waitFor();
    await page.getByText('다른 계정의 녹음이 남아 있', { exact: false }).waitFor();
    assert.deepEqual(await stored('jobs', 1), recording);
    assert.deepEqual(await stored('chunks', 3), chunks);
    assert.equal(await page.getByRole('button', { name: '음성 파일 저장', exact: true }).count(), 0);
    assert.deepEqual(sent, []);
    await signInAs('admin@example.com');
    await stored('jobs', 0);
    await stored('chunks', 0);
    assert.deepEqual(sent, ['chunk', 'chunk', 'chunk', 'stop']);

    await context.route(profile, (route) => route.fulfill({ status: 503, json: { ok: false } }));
    await page.evaluate(() => {
      localStorage.removeItem('realminute:device-recording-principal');
      localStorage.removeItem('realminute:device-recording-user');
    });
    await page.reload();
    await page.getByRole('button', { name: '새 회의', exact: true }).first().click();
    let releaseStart;
    const holdStart = new Promise((resolve) => { releaseStart = resolve; });
    await context.route('**/api/meetings/start', async (route) => {
      const response = await route.fetch();
      if (!route.request().postDataJSON().prepare) await holdStart;
      await route.fulfill({ response });
    });
    await context.route(discard, (route) => route.abort());
    const starting = page.waitForRequest((request) => request.url().endsWith('/api/meetings/start') && !request.postDataJSON().prepare);
    await record.click();
    await starting;
    await page.getByRole('button', { name: '녹음 시작 취소' }).click().catch(async () => {
      assert.fail(`Missing start cancellation control: ${await page.locator('body').innerText()}`);
    });
    releaseStart();
    assert.equal((await stored('jobs', 1))[0].step, 'discard');
    await page.goto('about:blank');
    await context.unroute(discard);
    sent.length = 0;
    await signInAs('member@example.com');
    await record.waitFor();
    assert.equal((await stored('jobs', 1))[0].step, 'discard');
    assert.deepEqual(sent, []);
    await signInAs('admin@example.com');
    await stored('jobs', 0);
    assert.deepEqual(sent, ['discard']);
  } finally {
    await context.close();
  }
}

(async () => {
  const home = mkdtempSync(join(tmpdir(), 'rm-auth-'));
  const shots = process.env.RM_AUTH_SHOTS;
  let server;
  let browser;
  try {
    server = await startServer(home);
    const { origin } = server;
    browser = await chromium.launch();
    const context = await browser.newContext({ viewport: SIZES.phone, colorScheme: 'light' });
    const page = await context.newPage();
    const requests = [];
    const pageErrors = [];
    page.on('request', (request) => requests.push(new URL(request.url()).pathname));
    page.on('pageerror', (error) => pageErrors.push(error.message));

    if (shots) await shoot(browser, origin, shots, ['setup']);
    await page.goto(`${origin}/setup#token=${server.setup}`);
    await page.getByRole('heading', { name: '초기 관리자 설정' }).waitFor();
    assert.equal(await page.getByLabel('초기화 코드').inputValue(), server.setup);
    assert.equal(new URL(page.url()).hash, '');
    await assertPhoneFits(page);
    await page.getByLabel('관리자 이메일').fill('admin@example.com');
    await page.getByLabel('표시 이름').fill('Admin');
    await page.getByLabel('새 비밀번호').fill(PASSWORD);
    await submit(page, '관리자 만들기');
    await page.getByText('첫 관리자 계정이 만들어졌습니다.').waitFor();
    await page.getByRole('link', { name: '로그인', exact: true }).click();
    await page.getByRole('heading', { name: '로그인' }).waitFor();
    await assertPhoneFits(page);

    await page.getByRole('button', { name: 'English' }).click();
    await page.getByRole('heading', { name: 'Sign in' }).waitFor();
    await page.reload();
    await page.getByRole('heading', { name: 'Sign in' }).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.lang), 'en');
    await page.getByRole('button', { name: '한국어' }).click();

    const scheme = () => page.evaluate(() => getComputedStyle(document.querySelector('main > div')).backgroundColor);
    const light = await scheme();
    await page.getByRole('switch', { name: '다크 모드' }).click();
    assert.notEqual(await scheme(), light);
    await page.reload();
    await page.getByRole('heading', { name: '로그인' }).waitFor();
    assert.equal(await page.getByRole('switch', { name: '다크 모드' }).getAttribute('aria-checked'), 'true');
    assert.notEqual(await scheme(), light);
    await page.getByRole('switch', { name: '다크 모드' }).click();
    assert.equal(await scheme(), light);

    await page.getByLabel('이메일').fill('admin@example.com');
    await page.getByLabel('비밀번호', { exact: true }).fill('wrong-password-value');
    await submit(page, '로그인');
    await page.getByRole('alert').getByText('계정 또는 비밀번호를 확인하세요.').waitFor();
    assert.deepEqual(requests.filter((path) => path.startsWith('/api/') || path.startsWith('/static/')), [],
      'a sign-in screen reached meeting routes');

    await signIn(page, origin, 'admin@example.com', PASSWORD, '?next=%2Fmeetings');
    await page.waitForURL(`${origin}/meetings`);
    await page.getByRole('button', { name: '계정 메뉴' }).waitFor();

    const invite = await adminPost(page, '/auth/invites', { groups: ['user'] });
    const member = await browser.newContext({ viewport: SIZES.phone });
    const joining = await member.newPage();
    joining.on('pageerror', (error) => pageErrors.push(error.message));
    await joining.goto(`${origin}${invite.link}`);
    await joining.getByText('초대 링크에서 코드를 불러왔습니다.').waitFor();
    assert.equal(new URL(joining.url()).hash, '');
    await assertPhoneFits(joining);
    await joining.getByLabel('이메일').fill('member@example.com');
    await joining.getByLabel('표시 이름').fill('Member');
    await joining.getByLabel('새 비밀번호').fill(PASSWORD);
    await submit(joining, '가입하기');
    await joining.getByText('가입이 완료되었습니다.').waitFor();

    // 해시만 다른 주소로 이동하면 문서를 새로 읽지 않는다.
    await joining.goto('about:blank');
    await joining.goto(`${origin}${invite.link}`);
    await joining.getByLabel('이메일').fill('other@example.com');
    await joining.getByLabel('표시 이름').fill('Other');
    await joining.getByLabel('새 비밀번호').fill(PASSWORD);
    await submit(joining, '가입하기');
    await joining.getByText('초대 링크를 사용할 수 없습니다.').waitFor();

    await joining.goto(`${origin}/reset`);
    await joining.getByText('재설정 링크는 이메일로 받습니다.').waitFor();
    assert.equal(await joining.locator('input').count(), 0);
    await askForReset(joining, origin, 'member@example.com');
    await assertPhoneFits(joining);
    await joining.goto(`${origin}${await mailedLink(server.mailbox, 'member@example.com', 1)}`);
    await joining.getByRole('heading', { name: '비밀번호 재설정' }).waitFor();
    await assertPhoneFits(joining);
    await joining.getByLabel('새 비밀번호').fill(NEW_PASSWORD);
    await submit(joining, '비밀번호 변경');
    await joining.getByText('비밀번호가 변경되었습니다.').waitFor();
    await signIn(joining, origin, 'member@example.com', NEW_PASSWORD);
    await joining.waitForURL(`${origin}/`);
    await joining.getByRole('button', { name: '계정 메뉴' }).waitFor();

    const elsewhere = await (await browser.newContext()).newPage();
    await askForReset(elsewhere, origin, 'member@example.com');
    await elsewhere.goto(`${origin}${await mailedLink(server.mailbox, 'member@example.com', 2)}`);
    await elsewhere.getByLabel('새 비밀번호').fill(PASSWORD);
    await submit(elsewhere, '비밀번호 변경');
    await elsewhere.getByText('비밀번호가 변경되었습니다.').waitFor();
    await joining.waitForURL(/\/login/, { timeout: 45_000 });
    await joining.getByRole('heading', { name: '로그인' }).waitFor();
    assert.equal(await joining.getByRole('button', { name: '계정 메뉴' }).count(), 0);
    assert.doesNotMatch(await joining.locator('body').innerText(), /Member|member@example\.com/);
    assert.equal(await page.getByRole('button', { name: '계정 메뉴' }).count(), 1);

    await recoverRecordingWithoutProfile(browser, origin);

    if (shots) await shoot(browser, origin, shots, ['login', 'signup#token=example', 'forgot', 'reset', 'reset#token=example']);
    assert.deepEqual(pageErrors, []);
  } finally {
    await browser?.close();
    server?.child.kill('SIGINT');
    rmSync(home, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exit(1); });

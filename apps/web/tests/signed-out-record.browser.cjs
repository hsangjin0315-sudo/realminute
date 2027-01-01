const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const { once } = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { chromium } = require('playwright');

const repo = path.resolve(__dirname, '../../..');
const dist = process.env.RM_WEB_DIST ?? path.join(repo, 'apps/web/dist');
const python = process.env.RM_OFFLINE_PYTHON ?? 'python3';
const PASSWORD = 'SyntheticStrongPassword1!';
const RECORD = ['realminute:device-recording-principal', 'realminute:device-recording-user',
  'realminute:device-recording-user-id', 'realminute-intake'];
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function until(fn, label, timeout = 15000) {
  const end = Date.now() + timeout;
  do {
    const result = await fn();
    if (result) return result;
    await delay(100);
  } while (Date.now() < end);
  throw new Error(label);
}

async function start(root, args, env, input = '') {
  const child = spawn(python, args, {
    cwd: repo, env: { ...process.env, HOME: root, PYTHONPATH: path.join(repo, 'server/src'), PYTHONUNBUFFERED: '1', ...env },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  let out = '';
  let errors = '';
  child.stderr.on('data', (data) => { errors += data; });
  child.stdout.on('data', (data) => { out += data; });
  child.stdin.write(input);
  const [, port] = await until(() => {
    if (child.exitCode !== null) throw new Error('server stopped: ' + errors);
    return out.match(/http:\/\/127\.0\.0\.1:(\d+)/);
  }, 'server did not start');
  return { child, port: Number(port) };
}

async function startPersonal(root, desktop) {
  const bin = path.join(root, 'bin');
  const data = path.join(root, 'data');
  const model = path.join(root, 'model.bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(model, 'synthetic');
  for (const name of ['ffmpeg', 'ffprobe', 'whisper-cli']) fs.writeFileSync(path.join(bin, name), '#!/bin/sh\nexit 1\n', { mode: 0o755 });
  const secret = randomBytes(32).toString('hex');
  const script = [path.join(repo, 'scripts/local_server.py'), '--data', data];
  if (!desktop) {
    const init = spawn(python, [...script, '--init', 'tester'], { cwd: repo, env: { ...process.env, HOME: root }, stdio: ['pipe', 'ignore', 'ignore'], detached: true });
    init.stdin.end(`${PASSWORD}\n${PASSWORD}\n`);
    assert.equal((await once(init, 'exit'))[0], 0);
  }
  const server = await start(root, [...script, '--port', '0', '--model', model, '--dist', dist, ...(desktop ? ['--desktop', '--no-phone-qr'] : [])],
    { PATH: `${bin}:${process.env.PATH}`, REALMINUTE_TOOL_PATH: bin }, desktop ? secret + '\n' : '');
  return { ...server, secret };
}

function startTeam(root, local, secret) {
  const data = path.join(root, 'data');
  return start(root, ['-m', 'realminute.teamserver', '--port', '0'], {
    REALMINUTE_WEB_DIR: dist, REALMINUTE_DATA_DIR: data, MINUTES_RECORDINGS_DIR: data, MINUTES_INTAKE_URL: 'https://intake.example',
    ...(local ? { REALMINUTE_AUTH_MODE: 'local', REALMINUTE_ALLOW_WEB_SETUP: '1' } : { REALMINUTE_PROXY_SECRET: secret }),
  });
}

const SIGN_IN_PAGE = '<!doctype html><title>provider sign-in</title><p>sign in</p>';

async function startSignInProxyStandIn(mode, server, secret) {
  const gate = { down: false, sessions: new Map(), heldLogout: null, logoutArrived: false, answerIntakeKey: true, intakeKeyDelay: 0 };
  const provider = http.createServer((_req, res) => { res.setHeader('Content-Type', 'text/html'); res.end(SIGN_IN_PAGE); }).listen(0, '127.0.0.1');
  await once(provider, 'listening');
  gate.providerOrigin = `http://localhost:${provider.address().port}`;
  const external = mode === 'proxy' || mode === 'access';
  const tokenOf = (req) => /(?:^|; )gate=([^;]+)/.exec(req.headers.cookie ?? '')?.[1];
  const forwarded = (req) => {
    const headers = { ...req.headers, host: `127.0.0.1:${server.port}` };
    if (headers.origin) headers.origin = `http://127.0.0.1:${server.port}`;
    if (new URL(req.url, 'http://gate').pathname === '/launch') headers['x-app-start'] = server.secret;
    if (external) {
      const user = gate.sessions.get(tokenOf(req)) ?? '';
      Object.assign(headers, { 'x-realminute-proxy-secret': secret, 'x-auth-request-user': user,
        'x-auth-request-email': user && `${user}@example.com`, 'x-auth-request-preferred-username': user, 'x-auth-request-groups': '' });
    }
    return headers;
  };
  const isLogout = (pathname) => pathname === '/logout' || pathname === '/cdn-cgi/access/logout';
  const front = http.createServer(async (req, res) => {
    if (gate.down) return req.socket.destroy();
    const { pathname, searchParams } = new URL(req.url, 'http://gate');
    if (pathname === '/api/meetings/intake-key') await delay(gate.intakeKeyDelay);
    if (isLogout(pathname)) { gate.logoutArrived = true; await gate.heldLogout; }
    if (external) {
      if (pathname === '/test-login') {
        const token = randomBytes(8).toString('hex');
        gate.sessions.set(token, searchParams.get('as'));
        return res.writeHead(302, { 'Set-Cookie': `gate=${token}; Path=/; HttpOnly`, Location: '/' }).end();
      }
      const leaving = mode === 'proxy' ? '/oauth2/sign_out' : '/cdn-cgi/access/logout';
      if (pathname === leaving) {
        gate.sessions.delete(tokenOf(req));
        return res.writeHead(302, { 'Set-Cookie': 'gate=; Path=/; Max-Age=0', Location: mode === 'proxy' ? '/' : gate.providerOrigin + '/' }).end();
      }
      if (mode === 'proxy' && !gate.sessions.has(tokenOf(req))) {
        const wantsJson = req.headers.accept === 'application/json';
        return res.writeHead(wantsJson ? 401 : 403, { 'Content-Type': wantsJson ? 'application/json' : 'text/html' }).end(wantsJson ? '{}' : SIGN_IN_PAGE);
      }
      if (!gate.sessions.has(tokenOf(req))) return res.writeHead(302, { Location: gate.providerOrigin + '/' }).end();
    }
    const upstream = http.request({ host: '127.0.0.1', port: server.port, method: req.method, path: req.url,
      headers: { ...forwarded(req), 'accept-encoding': 'identity' } }, (reply) => {
      if (pathname === '/api/meetings/intake-key' && reply.statusCode !== 401) {
        reply.resume();
        return res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({
          ok: true, enabled: true, url: 'https://intake.example', key: 'synthetic-key', expires_at: Date.now() / 1000 + 30 * 86400, record: true }));
      }
      const parts = [];
      reply.on('data', (part) => parts.push(part));
      reply.on('end', () => {
        let body = Buffer.concat(parts);
        const headers = { ...reply.headers };
        if (mode === 'access' && headers['content-type']?.startsWith('text/html')) body = Buffer.from(body.toString().replace(/ data-logout-csrf="[^"]*"/, ''));
        delete headers['transfer-encoding'];
        headers['content-length'] = body.length;
        res.writeHead(reply.statusCode, headers).end(body);
      });
    });
    upstream.on('error', () => req.socket.destroy());
    req.pipe(upstream);
  });
  front.on('upgrade', (req, socket) => {
    if (gate.down || (external && !gate.sessions.has(tokenOf(req)))) return socket.destroy();
    const upstream = http.request({ host: '127.0.0.1', port: server.port, path: req.url, headers: forwarded(req) });
    upstream.on('upgrade', (reply, tunnel) => {
      const lines = Object.entries(reply.headers).map(([name, value]) => `${name}: ${value}`).join('\r\n');
      socket.write(`HTTP/1.1 101 Switching Protocols\r\n${lines}\r\n\r\n`);
      socket.pipe(tunnel).pipe(socket);
      socket.on('error', () => tunnel.destroy());
      tunnel.on('error', () => socket.destroy());
    });
    upstream.on('response', () => socket.destroy());
    upstream.on('error', () => socket.destroy());
    upstream.end();
  });
  front.listen(0, '127.0.0.1');
  await once(front, 'listening');
  gate.origin = `http://127.0.0.1:${front.address().port}`;
  gate.close = () => { for (const each of [front, provider]) { each.close(); each.closeAllConnections(); } };
  return gate;
}

async function signIn(mode, gate, page, as = 'first') {
  if (mode === 'desktop') await page.goto(gate.origin + '/launch');
  else if (mode === 'solo') {
    await page.goto(gate.origin + '/');
    await page.locator('[name=user]').fill('tester');
    await page.locator('[name=password]').fill(PASSWORD);
    await page.getByRole('button', { name: '로그인' }).click();
  } else if (mode === 'local') {
    await page.goto(gate.origin + '/login');
    await page.getByLabel('이메일').fill('admin@example.com');
    await page.getByLabel('비밀번호', { exact: true }).fill(PASSWORD);
    await page.getByRole('button', { name: '로그인', exact: true }).click();
  } else await page.goto(gate.origin + '/test-login?as=' + as);
  if (mode === 'desktop') await page.getByRole('button', { name: '모두 건너뛰고 시작' }).click({ timeout: 3000 }).catch(() => {});
  await page.locator('[data-record-start]').waitFor();
}

const kept = (page) => page.evaluate((keys) => keys.filter((key) => localStorage.getItem(key) !== null), RECORD);
const confirmed = (page) => until(async () => {
  const keys = await kept(page);
  return keys.includes(RECORD[0]) && keys.includes('realminute-intake')
    && await page.evaluate(async () => !!(await caches.match('/api/meetings/offline-shell')) && !!navigator.serviceWorker.controller);
}, 'the signed-in page did not record its account');

async function openCutOff(context, gate) {
  gate.down = true;
  const page = await context.newPage();
  await page.goto(gate.origin + '/');
  assert.equal(await page.locator('#app').getAttribute('data-device-offline'), '1');
  await page.locator('[data-record-start]').waitFor();
  const result = { left: await kept(page), asksWho: await page.getByLabel('아이디').count() > 0 };
  await page.goto('about:blank');
  await page.close();
  gate.down = false;
  return result;
}

const logOut = async (page) => {
  await page.getByRole('button', { name: '계정 메뉴' }).click();
  await page.getByRole('menuitem', { name: '로그아웃' }).click({ noWaitAfter: true });
};
const signedOutPage = (page, gate) => until(async () => {
  const url = new URL(page.url());
  return url.origin === gate.providerOrigin || (url.origin === gate.origin && await page.locator('[data-record-start], #logout-status').count() === 0
    && await page.evaluate(() => document.readyState).catch(() => '') === 'complete');
}, 'no signed-out screen');

const SCENARIOS = {
  async 'logout'({ context, gate, page }) {
    await logOut(page);
    await signedOutPage(page, gate);
    await page.close();
  },
  async 'logout while another tab opens'({ context, gate, page }) {
    let release;
    gate.logoutArrived = false;
    gate.heldLogout = new Promise((resolve) => { release = resolve; });
    await logOut(page);
    await until(() => gate.logoutArrived, 'the server did not get the logout');
    const other = await context.newPage();
    await other.goto(gate.origin + '/');
    await confirmed(other);
    await other.close();
    release();
    gate.heldLogout = null;
    await signedOutPage(page, gate);
    await page.close();
  },
  async 'session ended with no tab open'({ context, gate, page }) {
    await page.goto('about:blank');
    await context.clearCookies();
    await page.goto(gate.origin + '/');
    await signedOutPage(page, gate);
    await page.close();
  },
};

const useSyntheticMicrophone = () => {
  navigator.mediaDevices.getUserMedia = async () => {
    const audio = new AudioContext();
    const tone = audio.createOscillator();
    const stream = audio.createMediaStreamDestination();
    tone.connect(stream);
    tone.start();
    return stream.stream;
  };
};
const keptParts = (page) => page.evaluate(() => new Promise((resolve, reject) => {
  const opening = indexedDB.open('enp-minute-outbox', 1);
  opening.onerror = () => reject(opening.error);
  opening.onsuccess = () => {
    const counting = opening.result.transaction('chunks').objectStore('chunks').count();
    counting.onsuccess = () => { opening.result.close(); resolve(counting.result); };
  };
}));

async function cloudStandIn(context, gate) {
  const cloud = { requests: 0, parts: new Set(), sealed: null };
  const headers = { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': '*' };
  await context.route('https://intake.example/**', async (route) => {
    if (gate.down) return route.abort();
    const request = route.request();
    if (request.method() === 'OPTIONS') return route.fulfill({ status: 204, headers });
    cloud.requests += 1;
    const [, one] = /\/parts(?:\/(\d+))?$/.exec(request.url()) ?? [];
    if (one) cloud.parts.add(Number(one));
    else if (request.url().endsWith('/parts')) {
      const body = request.postDataBuffer();
      for (let at = 0; at < body.length; at += 8 + body.readUInt32BE(at + 4)) cloud.parts.add(body.readUInt32BE(at));
    } else if (request.url().endsWith('/seal')) cloud.sealed = request.postDataJSON();
    await route.fulfill({ headers, json: { ok: true, parts: [...cloud.parts], sealed: !!cloud.sealed, done: !!cloud.sealed, session_id: null } });
  });
  return cloud;
}

async function checkCloudRecordingResumes(mode, gate, browser) {
  const context = await browser.newContext();
  await context.addInitScript(useSyntheticMicrophone);
  context.setDefaultTimeout(15000);
  const cloud = await cloudStandIn(context, gate);
  const first = await context.newPage();
  await signIn(mode, gate, first);
  await confirmed(first);
  await first.close();

  gate.down = true;
  const cutOff = await context.newPage();
  await cutOff.goto(gate.origin + '/');
  await cutOff.locator('[data-record-start]').click();
  await until(async () => await keptParts(cutOff) >= 3, 'the cut-off recording was not kept');
  await cutOff.getByRole('button', { name: '마치기', exact: true }).first().click();
  await cutOff.getByRole('dialog', { name: '녹음을 마칠까요?' }).getByRole('button', { name: /^마치/ }).first().click();
  await cutOff.getByRole('dialog', { name: '녹음을 마칠까요?' }).waitFor({ state: 'hidden' });
  await delay(1000);
  const recorded = await keptParts(cutOff);
  await cutOff.close();
  gate.down = false;

  const endSession = async () => {
    await context.clearCookies();
    const page = await context.newPage();
    await page.goto(gate.origin + '/');
    await signedOutPage(page, gate);
    await delay(1000);
    return page;
  };
  const page = await endSession();
  if (mode === 'proxy' || mode === 'access') {
    await signIn(mode, gate, page, 'second');
    await confirmed(page);
    await delay(3000);
    assert.equal(cloud.requests, 0, 'another account does not send the recording');
    assert.equal(await keptParts(page), recorded, 'the recording stays on the device');
    await page.close();
  }
  const again = page.isClosed() ? await endSession() : page;
  gate.intakeKeyDelay = 800;
  await signIn(mode, gate, again);
  await until(() => cloud.sealed, `${mode}: the recording was not sent after signing in again`);
  gate.intakeKeyDelay = 0;
  assert.equal(cloud.parts.size, recorded, 'every kept part arrived');
  assert.equal(cloud.sealed.parts, recorded);
  console.log(`ok ${mode}: a cloud recording made while cut off is sent after signing in again (${recorded} parts)`);
  await context.close();
}

async function check(mode) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-signed-out-'));
  const secret = randomBytes(32).toString('hex');
  const failed = [];
  let server;
  let gate;
  let browser;
  try {
    server = mode === 'solo' || mode === 'desktop' ? await startPersonal(root, mode === 'desktop') : await startTeam(root, mode === 'local', secret);
    gate = await startSignInProxyStandIn(mode, server, secret);
    browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] });
    if (mode === 'local') {
      const token = /\/setup#token=(\S+)/.exec(await until(() => {
        try { return fs.readFileSync(path.join(root, 'data/_auth/setup-link.txt'), 'utf8'); } catch { return ''; }
      }, 'no setup link'))[1];
      const reply = await fetch(gate.origin + '/auth/setup', { method: 'POST', headers: { 'Content-Type': 'application/json', Origin: gate.origin },
        body: JSON.stringify({ token, email: 'admin@example.com', name: 'Admin', password: PASSWORD }) });
      assert.ok(reply.ok, await reply.text());
    }
    for (const [name, run] of Object.entries(SCENARIOS)) {
      const context = await browser.newContext();
      const page = await context.newPage();
      page.setDefaultTimeout(15000);
      await signIn(mode, gate, page);
      await confirmed(page);
      const signedIn = await openCutOff(context, gate);
      assert.ok(signedIn.left.includes(RECORD[0]) && !signedIn.asksWho, 'a signed-in person keeps working while cut off');
      await run({ context, gate, page });
      await delay(1000);
      const after = await openCutOff(context, gate);
      const ok = after.left.length === 0 && after.asksWho;
      console.log(`${ok ? 'ok' : 'LEFT'} ${mode}: ${name} ${JSON.stringify(after)}`);
      if (!ok) failed.push(`${mode}: ${name}`);
      const again = await context.newPage();
      await signIn(mode, gate, again);
      await confirmed(again);
      await again.close();
      const back = await openCutOff(context, gate);
      assert.ok(back.left.includes(RECORD[0]) && !back.asksWho, 'the same account works cut off again after signing in');
      await context.close();
    }
    if (['local', 'proxy', 'access'].includes(mode)) await checkCloudRecordingResumes(mode, gate, browser);
  } finally {
    await browser?.close();
    gate?.close();
    if (server && server.child.exitCode === null) {
      const exited = once(server.child, 'exit');
      server.child.kill('SIGTERM');
      await exited;
    }
    fs.rmSync(root, { recursive: true, force: true });
  }
  return failed;
}

(async () => {
  const modes = process.argv.length > 2 ? process.argv.slice(2) : ['local', 'solo', 'desktop', 'proxy', 'access'];
  const failed = [];
  for (const mode of modes) failed.push(...await check(mode));
  assert.deepEqual(failed, []);
})().catch((error) => { console.error(error); process.exitCode = 1; });

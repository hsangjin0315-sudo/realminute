// 클라우드 녹음 끝까지 시험: 실제 Chromium(가짜 마이크) → 로컬 Worker(wrangler dev, 로컬 R2) → 가져오기 → 임시 백엔드.
// 회의 서비스·모델·실제 마이크는 쓰지 않는다. 전사는 늘 실패하는 대역으로 바꾸고, 포트 18977·18787을 쓴다.
//   (cd apps/web && npm run build) && node apps/intake/tests/cloud-recording.e2e.cjs [ABCD]
const W = require('node:path').resolve(__dirname, '../../..');
const { chromium } = require(W + '/apps/web/node_modules/playwright');
const { spawn } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const net = require('net');
const S = fs.mkdtempSync(require('node:os').tmpdir() + '/rm-cloud-e2e-');
const ONLY = process.argv[2] || 'ABCD';
fs.writeFileSync(S + '/stub_transcribe.py', 'import sys\nprint("stub transcribe: no model in tests", file=sys.stderr)\nsys.exit(1)\n');
fs.writeFileSync(S + '/backend.py', `import sys
from pathlib import Path
from http.server import ThreadingHTTPServer
sys.path[:0] = ["${W}/server/src", "${W}/server/tests"]
from realminute import web
from realminute.recording import RecordingServer
import test_web
web._MEET_BACKEND = RecordingServer("127.0.0.1", 0, Path(sys.argv[2]) / "recordings", bind=False)
print("backend up", flush=True)
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), test_web._Host).serve_forever()
`);
const KS = crypto.randomBytes(24).toString('hex'), PT = crypto.randomBytes(24).toString('hex');
fs.writeFileSync(S + '/dev.vars', `INTAKE_KEY_SECRET=${KS}\nPULL_TOKEN=${PT}\n`, { mode: 0o600 });
fs.writeFileSync(S + '/wrangler.toml', `name = "rm-e2e"
main = "${W}/apps/intake/src/index.ts"
compatibility_date = "2026-09-01"
[vars]
ALLOWED_ORIGINS = ""
ORIGIN = "http://127.0.0.1:18977"
[[r2_buckets]]
binding = "INTAKE"
bucket_name = "e2e-local"
[assets]
directory = "${W}/apps/web/dist"
binding = "ASSETS"
run_worker_first = true
`);
const procs = {};
const log = (m) => console.log(`[e2e ${new Date().toISOString().slice(11, 19)}] ${m}`);
const up = (port) => new Promise((res) => { const s = net.connect(port, '127.0.0.1', () => { s.end(); res(true); }); s.on('error', () => res(false)); });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitPort(port, want = true) { for (let i = 0; i < 120; i++) { if ((await up(port)) === want) return; await sleep(500); } throw new Error('port ' + port); }
function start(name, cmd, args, env) {
  const out = fs.openSync(`${S}/${name}.log`, 'a');
  procs[name] = spawn(cmd, args, { env: { PATH: process.env.PATH, HOME: process.env.HOME, ...env }, stdio: ['ignore', out, out], detached: true });
}
function stop(name) { const p = procs[name]; if (p) { try { process.kill(-p.pid, 'SIGTERM'); } catch {} delete procs[name]; } }
const backendEnv = { HOME: S + '/home', XDG_DATA_HOME: S + '/data', PYTHONDONTWRITEBYTECODE: '1', MINUTES_TRANSCRIBE_SCRIPT: S + '/stub_transcribe.py' };
async function backendUp() { start('backend', 'python3', [S + '/backend.py', '18977', S + '/data'], backendEnv); await waitPort(18977); }
async function backendDown() { stop('backend'); await waitPort(18977, false); }
function pullerUp() {
  start('puller', 'python3', ['-m', 'realminute.intake', 'pull', '--backend', 'http://127.0.0.1:18977', '--interval', '2',
    '--state-dir', S + '/state', '--header', 'Tailscale-User-Login: admin@example.com', '--owner-header', 'X-Meetings-User',
    '--notify-cmd', S + '/notify.sh'],
    { PYTHONPATH: W + '/server/src', PYTHONDONTWRITEBYTECODE: '1', MINUTES_INTAKE_URL: 'http://127.0.0.1:18787', MINUTES_INTAKE_PULL_TOKEN: PT });
}
const b64u = (b) => Buffer.from(b).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
function mint(email) { const exp = Math.floor(Date.now() / 1000) + 86400; const sig = crypto.createHmac('sha256', KS).update(`v1|${email}|${exp}`).digest(); return { key: `v1.${b64u(email)}.${exp}.${b64u(sig)}`, exp }; }
async function api(path) { const r = await fetch('http://127.0.0.1:18977' + path); return r.json(); }
async function sessions() { return (await api('/api/meetings/sessions')).sessions || []; }
async function until(fn, ms, what) { const t = Date.now(); for (;;) { let v = null; try { v = await fn(); } catch {} if (v) return v; if (Date.now() - t > ms) throw new Error('timeout: ' + what); await sleep(1000); } }
const SHELL = (offline) => `<!doctype html><html lang="ko" data-theme="light"><link rel="stylesheet" href="/static/app/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"${offline ? ' data-offline="1"' : ''} data-product="Demo Minute"></div><script type="module" src="/static/app/meetings-app.js"></script></html>`;

async function page(browser, { offline = false } = {}) {
  const ctx = await browser.newContext({ permissions: ['microphone'], viewport: { width: 1280, height: 900 } });
  const { key, exp } = mint('member@example.com');
  const cfg = { url: 'http://127.0.0.1:18787', key, expiresAt: exp, record: true };
  await ctx.addInitScript((c) => localStorage.setItem('realminute-intake', JSON.stringify(c)), cfg);
  await ctx.route('**/*', async (route) => {
    const u = new URL(route.request().url());
    if (u.pathname === '/' || u.pathname === '/meetings') return route.fulfill({ contentType: 'text/html', body: SHELL(offline) });
    if (u.pathname.startsWith('/static/app/')) return route.fulfill({ contentType: u.pathname.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(W + '/apps/web/dist/' + u.pathname.slice(12)) });
    if (u.pathname === '/api/meetings/intake-key') return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, enabled: true, url: cfg.url, key, expires_at: exp, record: true }) });
    if (u.pathname === '/api/meetings/profile-options') return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, audiences: [], short_confirm_sec: 5 }) });
    // 시험에서는 Worker가 다른 포트의 서버로 넘기므로 Origin을 서버 주소로 맞춘다(운영은 같은 주소라 그대로 같다).
    if (u.pathname.startsWith('/api/') && route.request().headers().origin) {
      const resp = await route.fetch({ headers: { ...route.request().headers(), origin: 'http://127.0.0.1:18977' } });
      return route.fulfill({ response: resp });
    }
    return route.continue();
  });
  const p = await ctx.newPage();
  p.errors = [];
  p.on('pageerror', (e) => p.errors.push(e.message));
  p.seen = [];
  p.on('response', (r) => { const path = new URL(r.url()).pathname; if (path.startsWith('/api/meetings/')) p.seen.push(r.request().method() + ' ' + path + ' ' + r.status()); });
  await p.goto('http://127.0.0.1:18787/');
  await p.getByRole('button', { name: '녹음 시작', exact: true }).waitFor();
  return p;
}
async function record(p, title, secs, { attach = false, cancel = false } = {}) {
  if (attach) {
    await p.getByRole('button', { name: '올리기', exact: true }).click();
    const chooser = p.waitForEvent('filechooser');
    await p.getByRole('menuitem', { name: '관련 자료', exact: true }).click();
    await (await chooser).setFiles({ name: 'agenda.txt', mimeType: 'text/plain', buffer: Buffer.from('Synthetic agenda for a demo meeting.') });
    await p.getByText('관련 자료를 올렸습니다.').or(p.getByText('관련 자료를 자료 묶음에 올렸습니다.')).first().waitFor();
  }
  await p.getByRole('button', { name: '녹음 시작', exact: true }).click();
  await p.getByRole('button', { name: '마치기', exact: true }).waitFor();
  await p.locator('#note-title:enabled').fill(title);
  await sleep(secs * 1000);
  if (cancel) { await p.getByRole('button', { name: '취소', exact: true }).click(); await p.getByRole('button', { name: '녹음 취소', exact: true }).click(); }
  else { await p.getByRole('button', { name: '마치기', exact: true }).click(); await p.getByRole('button', { name: '마치고 만들기', exact: true }).click(); }
}
const dock = (p) => p.locator('[aria-label="녹음·올리기·진행 상태"]').innerText();
const check = (ok, msg) => { if (!ok) throw new Error('FAIL ' + msg); log('ok   ' + msg); };
const sess = async (sid) => (await api('/api/meetings/session?id=' + sid)).session;

(async () => {
  fs.mkdirSync(S + '/home', { recursive: true });
  fs.writeFileSync(S + '/notify.sh', `#!/bin/sh\ncat >> ${S}/alerts.txt\n`, { mode: 0o755 });
  start('worker', 'npx', ['--prefix', W + '/apps/intake', 'wrangler', 'dev', '--config', S + '/wrangler.toml', '--env-file', S + '/dev.vars', '--port', '18787', '--ip', '127.0.0.1', '--persist-to', S + '/r2'], {});
  await waitPort(18787);
  await backendUp();
  pullerUp();
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    let p;
    if (ONLY.includes('A')) {
      // A. 서버가 켜진 채 녹음: 녹음 중에 세션 번호를 받고, 마치면 서버가 회의록을 요청한다.
      p = await page(browser);
      const before = (await sessions()).length;
      const recP = record(p, 'Cloud A demo', 20);
      await sleep(19000);
      const lastDuring = await p.evaluate(() => localStorage.getItem('ax-meetings-last-session'));
      await recP;
      const a = await until(async () => (await sessions()).find((s) => s.title === 'Cloud A demo' && s.status === 'completed'), 60000, 'A completed');
      check(!!lastDuring && lastDuring === a.session_id, `A: 녹음 중에 서버 세션 번호를 받음 (${lastDuring})`);
      const sa = await sess(a.session_id);
      fs.writeFileSync(S + '/session-a.json', JSON.stringify(sa, null, 1));
      check(sa.chunks_received >= 18, `A: 조각 ${sa.chunks_received}개 받음`);
      await until(async () => (await sess(a.session_id)).transcribe_status !== 'idle', 30000, 'A transcribe');
      check(true, 'A: 회의록 요청됨(시험용 전사는 실패하도록 둠)');
      check((await sessions()).length === before + 1, 'A: 세션 1개만 생김');
      check(p.errors.length === 0, 'A: 화면 오류 없음 ' + p.errors.join('; '));
      check(!p.seen.some((x) => /POST \/api\/meetings\/(start|chunk|stop|discard) /.test(x)), 'A: 기기는 시작·조각·마침을 서버에 직접 보내지 않음');
      check(!p.seen.some((x) => / 403$/.test(x)), 'A: 거절된 서버 요청 없음 ' + p.seen.filter((x) => / 4\d\d$/.test(x)).join(', '));
      await p.context().close();
    }
    if (ONLY.includes('B')) {
      // B. 서버·가져오기가 꺼진 채 녹음 → 봉인 → 서버가 켜지면 처리.
      stop('puller'); await backendDown();
      p = await page(browser, { offline: true });
      await record(p, 'Cloud B demo', 17);
      await until(async () => (await dock(p)).includes('서버가 받으면'), 30000, 'B sealed');
      check(true, 'B: 서버가 꺼진 채 녹음을 마치고 클라우드에 맡김');
      const sealed = await dock(p);
      check(sealed.split('서버가 받으면').length === 2 && !sealed.includes('남은 음성을'), 'B: 도크에 이 녹음의 안내가 한 줄만 남음 ' + JSON.stringify(sealed));
      await backendUp(); pullerUp();
      const b = await until(async () => (await sessions()).find((s) => s.title === 'Cloud B demo' && s.status === 'completed'), 60000, 'B completed');
      const sb = await sess(b.session_id);
      check(sb.chunks_received >= 15, `B: 조각 ${sb.chunks_received}개 받음`);
      await until(async () => (await sess(b.session_id)).transcribe_status !== 'idle', 30000, 'B transcribe');
      check(true, 'B: 서버가 켜진 뒤 회의록 요청됨');
      check(p.errors.length === 0, 'B: 화면 오류 없음 ' + p.errors.join('; '));
      await p.context().close();
    }
    if (ONLY.includes('C')) {
      // C. 녹음 취소 → 서버가 받아 휴지통으로.
      p = await page(browser);
      await record(p, 'Cloud C demo', 7, { cancel: true });
      await until(async () => fs.readdirSync(S + '/state').some((f) => { const st = JSON.parse(fs.readFileSync(S + '/state/' + f)); return st.done && (st.steps || []).some((x) => x.path === '/api/meetings/discard'); }), 60000, 'C discarded');
      check(!(await sessions()).some((s) => s.title === 'Cloud C demo'), 'C: 취소한 녹음은 지난 회의 목록에서 빠짐(휴지통)');
      await p.context().close();
    }
    if (ONLY.includes('D')) {
      // D. 참고 파일이 있는 녹음 → 서버가 마친 뒤 기기가 파일을 붙여 회의록 요청.
      p = await page(browser);
      await record(p, 'Cloud D demo', 17, { attach: true });
      const d = await until(async () => (await sessions()).find((s) => s.title === 'Cloud D demo' && s.status === 'completed'), 60000, 'D completed');
      await until(async () => (await sess(d.session_id)).transcribe_status !== 'idle', 90000, 'D transcribe');
      const sd = await sess(d.session_id);
      fs.writeFileSync(S + '/session-d.json', JSON.stringify(sd, null, 1));
      check(p.seen.includes('POST /api/meetings/attachment 200') && p.seen.includes('POST /api/meetings/transcribe 202'), 'D: 서버가 마친 뒤 기기가 참고 파일을 붙이고 회의록 요청');
      check(!p.seen.some((x) => x.startsWith('POST /api/meetings/stop') || x.startsWith('POST /api/meetings/start') || x.startsWith('POST /api/meetings/chunk')), 'D: 기기는 시작·조각·마침을 서버에 직접 보내지 않음');
      check(p.errors.length === 0, 'D: 화면 오류 없음 ' + p.errors.join('; '));
      await p.context().close();
    }
    const left = await (await fetch('http://127.0.0.1:18787/intake/v1/pull', { headers: { Authorization: 'Bearer ' + PT } })).json();
    const open = await (await fetch('http://127.0.0.1:18787/intake/v1/pull/open', { headers: { Authorization: 'Bearer ' + PT } })).json();
    check(left.items.length === 0 && open.items.length === 0, '클라우드에 남은 녹음 없음');
    log('ALL PASS (' + S + ')');
  } catch (e) {
    log(e.stack || String(e));
    process.exitCode = 1;
  } finally {
    await browser.close();
    for (const n of Object.keys(procs)) stop(n);
  }
})();

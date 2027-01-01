const fs = require('node:fs');
const path = require('node:path');
const { applyCas, readInfo } = require('./info-wire.cjs');
const { memoStore } = require('./memo-wire.cjs');

const DIST = path.resolve(__dirname, '../dist');
const ORIGIN = 'https://realminute.example';
const ME = { id: 'owner@example.com', name: 'Example Owner', screen: 'screen-1' };

function meetingWorld({ finished = ['Example finished meeting A', 'Example finished meeting B'], intake = false } = {}) {
  const sessions = new Map();
  const stores = new Map();
  const memos = {
    get: (sid) => stores.get(sid)?.blocks(),
    set: (sid, blocks) => stores.set(sid, memoStore(blocks)),
    has: (sid) => stores.has(sid),
    values: () => [...stores.values()].map((m) => m.blocks()),
  };
  const store = (sid) => { if (!stores.has(sid)) stores.set(sid, memoStore([])); return stores.get(sid); };
  const guests = new Map();
  let seq = 0;
  for (const title of finished) {
    const sid = `example-finished-${++seq}`;
    sessions.set(sid, { session_id: sid, title, status: 'completed', status_bucket: 'active', owner: ME.id, owner_name: ME.name, note_revision: 'r1', duration_seconds: 600, meeting_date: '2026-10-20' });
    memos.set(sid, [{ id: `${sid}-m1`, text: `Example memo for ${title}` }]);
  }
  const world = {
    sessions, memos, guests, sockets: [], frames: [], infoPosts: [], memoPosts: [],
    cloud: { sessionId: null, done: false, seals: 0 },
    memoJoins() { return world.frames.filter((f) => f.t === 'edit.join' && f.doc === 'memo').length; },
    focus() { return world.frames.filter((f) => f.t === 'focus' && f.socket === world.sockets.length).at(-1)?.sid ?? null; },
    broadcast(sid) {
      for (const event of store(sid).takeEvents()) for (const ws of world.sockets) { try { ws.send(JSON.stringify({ ...event, sid })); } catch {} }
    },
    prepared() { return [...sessions.values()].find((s) => s.status === 'preparing' || s.status === 'recording') ?? null; },
    async install(context) {
      if (intake) {
        await context.addInitScript((origin) => {
          if (!localStorage.getItem('realminute-intake')) {
            localStorage.setItem('realminute-intake', JSON.stringify({ url: origin, key: 'example-key', expiresAt: 4102444800, record: true }));
          }
        }, ORIGIN);
      }
      await context.route('**/*', (route) => world.http(route));
      await context.routeWebSocket('**/api/meetings/ws**', (ws) => world.socket(ws));
    },
    socket(ws) {
      world.sockets.push(ws);
      const socket = world.sockets.length;
      ws.onMessage((raw) => {
        const msg = JSON.parse(String(raw));
        world.frames.push({ ...msg, socket });
      });
      ws.send(JSON.stringify({ t: 'hello', me: ME, sessions: [], presence: { online: [], editing: {}, people: [] } }));
    },
    announce(s) {
      const ws = world.sockets.at(-1);
      const info_rev = readInfo({ session: s, participants: guests.get(s.session_id) ?? '' }).info_rev;
      try { ws?.send(JSON.stringify({ t: 'session', session: { ...s, info_rev } })); } catch {}
    },
    async http(route) {
      const request = route.request();
      const url = new URL(request.url());
      const p = url.pathname;
      if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
      if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(DIST, p.slice(1))) });
      let body = null;
      try { body = request.postDataJSON(); } catch { body = null; }
      const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
      const sid = url.searchParams.get('id') ?? url.searchParams.get('session_id') ?? body?.session_id ?? null;
      if (p.startsWith('/intake/v1/items/')) {
        const rest = p.slice('/intake/v1/items/'.length);
        if (request.method() === 'GET' && !rest.includes('/')) {
          return json({ ok: true, parts: [], ...(world.cloud.sessionId ? { session_id: world.cloud.sessionId } : {}), done: world.cloud.done, sealed: world.cloud.seals > 0 });
        }
        if (rest.endsWith('/seal')) world.cloud.seals += 1;
        return json({ ok: true });
      }
      if (p.endsWith('/profile-options')) return json({ ok: true, audiences: [{ id: 'internal', copies: '내부 기록용 1부' }], short_confirm_sec: 1 });
      if (p.endsWith('/projects')) return json({ ok: true, projects: [] });
      if (p.endsWith('/facets')) return json({ ok: true, projects: [], participants: [] });
      if (p.endsWith('/sessions')) {
        const rows = [...sessions.values()].filter((s) => s.status !== 'deleted').reverse();
        return json({ ok: true, sessions: rows, total: rows.length });
      }
      if (p.endsWith('/session')) {
        const s = sessions.get(sid);
        return s && s.status !== 'deleted' ? json({ ok: true, session: s }) : json({ ok: false, error: '회의가 없습니다' }, 404);
      }
      if (p.endsWith('/inputs')) {
        const info = readInfo({ session: sessions.get(sid) ?? {}, participants: guests.get(sid) ?? '' });
        if (url.searchParams.get('part') === 'memo') return json({ ok: true, session_id: sid, ...store(sid).read() });
        return json(url.searchParams.get('part') === 'info' ? { ok: true, ...info } : { ok: true, memo_blocks: store(sid).blocks(), ...info });
      }
      if (p.endsWith('/start')) {
        if (body?.prepare) {
          const id = `example-prepared-${++seq}`;
          const s = { session_id: id, title: 'Example recording meeting', status: 'preparing', status_bucket: 'active', owner: ME.id, owner_name: ME.name, note_revision: 'r1' };
          sessions.set(id, s);
          store(id).mergeOutside(body.memo_blocks);
          world.announce(s);
          return json({ ok: true, session_id: id, session: s });
        }
        const id = body?.prepared_session_id && sessions.get(body.prepared_session_id)?.status === 'preparing' ? body.prepared_session_id : `example-started-${++seq}`;
        const prev = sessions.get(id);
        const s = { ...(prev ?? { session_id: id, title: 'Example recording meeting', status_bucket: 'active', owner: ME.id, owner_name: ME.name, note_revision: 'r1' }), status: 'recording', recording_started_at: body?.recording_started_at ?? null, recording_source: 'portal_recording' };
        sessions.set(id, s);
        store(id).mergeOutside(body?.memo_blocks);
        world.broadcast(id);
        world.announce(s);
        return json({ ok: true, session_id: id, session: s });
      }
      if (p.endsWith('/stop')) {
        const s = sessions.get(sid);
        if (s) { s.status = 'completed'; s.duration_seconds = 5; world.announce(s); }
        if (sid) { store(sid).mergeOutside(body?.memo_blocks); world.broadcast(sid); }
        return json({ ok: true, session: s });
      }
      if (p.endsWith('/discard') || p.endsWith('/delete')) {
        const s = sessions.get(sid);
        if (s && body?.empty_preparing_only) return json({ ok: false, error: '내용이 있는 회의입니다' }, 409);
        if (s) { s.status = 'deleted'; s.status_bucket = 'deleted'; world.announce(s); }
        return json({ ok: true });
      }
      if (p.endsWith('/memo') && body?.info_cas) {
        world.infoPosts.push(body);
        const record = { session: sessions.get(sid) ?? {}, participants: guests.get(sid) ?? '' };
        const saved = applyCas(record, body);
        guests.set(sid, record.participants);
        if (sessions.has(sid)) world.announce(sessions.get(sid));
        return json(saved);
      }
      if (p.endsWith('/memo') && body?.memo_lines) {
        world.memoPosts.push(body);
        const out = store(sid).post(body);
        world.broadcast(sid);
        return json(out.data, out.status);
      }
      if (p.endsWith('/memo') && Array.isArray(body?.memo_blocks)) {
        store(sid).mergeOutside(body.memo_blocks);
        world.broadcast(sid);
        return json({ ok: false, block: 'note-revision', error: '복원 전의 노트에서는 저장할 수 없습니다.' }, 412);
      }
      if (p.endsWith('/memo')) return json({ ok: true, session: sessions.get(sid) });
      if (p.endsWith('/transcribe')) return json({ ok: true, job_id: `job-${sid}` });
      if (p.endsWith('/job')) return json({ ok: true, job: { session_id: sid, stage: 'awaiting_answer', result: {} } });
      if (p.endsWith('/versions')) return json({ ok: true, versions: [], current_version: null });
      if (p.endsWith('/chat')) return json({ ok: true, messages: [] });
      if (p.endsWith('/recovery/status')) return json({ ok: true });
      return json({ ok: true });
    },
  };
  return world;
}

async function shownSid(page) {
  return page.evaluate(() => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') ?? null);
}

async function menuItems(page) {
  const note = page.locator('[data-note-sid]');
  await note.getByRole('button', { name: '더 보기', exact: true }).first().click();
  const items = await page.getByRole('menuitem').allInnerTexts();
  await page.keyboard.press('Escape');
  return items.map((t) => t.trim());
}

module.exports = { meetingWorld, shownSid, menuItems, ORIGIN };

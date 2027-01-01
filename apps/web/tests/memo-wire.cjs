const crypto = require('node:crypto');

const LINE_ID = /^[\w\-.]{1,64}$/;
const WRITE_ID = /^[A-Za-z0-9_-]{1,64}$/;
const SOURCES = ['pre', 'recording', 'post', 'none'];
const WRITES_KEPT = 32;
const LINES_MAX = 1000;
const NONEMPTY_MAX = 500;
const TEXT_MAX = 5000;
const TOTAL_MAX = 20000;
const BASE_MAX = 64;

const norm = (t) => t.replace(/[ \t]+\n/g, '\n').trimEnd();
const view = (l) => ({ text: l.text, clock_ts: l.clock_ts, audio_sec: l.audio_sec, source: l.source });
const tokenOf = (v) => crypto.createHash('sha256').update(JSON.stringify([norm(v.text), v.clock_ts, v.audio_sec, v.source])).digest('hex').slice(0, 16);

function cleanValue(v) {
  if (!v || typeof v !== 'object' || typeof v.text !== 'string' || v.text.length > TEXT_MAX) return null;
  if (v.clock_ts !== null && (typeof v.clock_ts !== 'string' || v.clock_ts.length > 64)) return null;
  if (v.audio_sec !== null && (typeof v.audio_sec !== 'number' || !Number.isFinite(v.audio_sec) || v.audio_sec < 0 || v.audio_sec > 86400)) return null;
  if (typeof v.source !== 'string' || !SOURCES.includes(v.source)) return null;
  return { text: norm(v.text), clock_ts: v.clock_ts, audio_sec: v.audio_sec, source: v.source };
}

function wellFormed(body) {
  if (!body || typeof body !== 'object' || Object.keys(body).sort().join() !== 'memo_lines,session_id') return false;
  if (typeof body.session_id !== 'string' || !Array.isArray(body.memo_lines) || !body.memo_lines.length || body.memo_lines.length > LINES_MAX) return false;
  const ids = new Set();
  for (const op of body.memo_lines) {
    if (!op || typeof op !== 'object' || typeof op.id !== 'string' || !LINE_ID.test(op.id) || ids.has(op.id)) return false;
    ids.add(op.id);
    if (typeof op.write !== 'string' || !WRITE_ID.test(op.write)) return false;
    if (op.group !== undefined && (typeof op.group !== 'string' || !WRITE_ID.test(op.group))) return false;
    const baseOk = typeof op.base === 'string' && op.base.length > 0 && op.base.length <= BASE_MAX;
    if (op.op === 'put') {
      if (op.base !== null && !baseOk) return false;
      if (!('value' in op)) return false;
      if (op.after !== undefined && op.after !== null && typeof op.after !== 'string') return false;
    } else if (op.op === 'del') {
      if (!baseOk) return false;
    } else return false;
  }
  return true;
}

const lineOf = (b, rev = 0) => {
  const v = { text: typeof b.text === 'string' ? b.text : '', clock_ts: typeof b.clock_ts === 'string' ? b.clock_ts : null,
    audio_sec: typeof b.audio_sec === 'number' ? b.audio_sec : null, source: typeof b.source === 'string' ? b.source : 'none' };
  return { id: b.id, ...v, token: tokenOf(v), rev, w: '', recent: [] };
};

function memoStore(blocks = []) {
  const s = { rev: 0, lines: new Map(), order: [], events: [] };
  for (const b of blocks) { s.lines.set(b.id, lineOf(b)); s.order.push(b.id); }
  const prevOf = (id) => { const i = s.order.indexOf(id); return i > 0 ? s.order[i - 1] : null; };
  const current = (l, status) => ({ id: l.id, status, token: l.token, value: view(l), rev: l.rev });
  const changed = (id) => {
    const l = s.lines.get(id);
    s.events.push({ t: 'memo.line', id, line: l ? view(l) : null, token: l ? l.token : null, after: l ? prevOf(id) : null, rev: s.rev });
  };
  const remember = (l, w) => { l.w = w; l.recent.push(w); if (l.recent.length > WRITES_KEPT) l.recent.shift(); };
  const fits = (id, text) => {
    const others = [...s.lines.values()].filter((l) => l.id !== id);
    return others.length < LINES_MAX && others.filter((l) => l.text.trim()).length + (text.trim() ? 1 : 0) <= NONEMPTY_MAX
      && others.reduce((n, l) => n + l.text.length, 0) + text.length <= TOTAL_MAX;
  };
  const valueOf = (op) => { const v = cleanValue(op.value); return v && fits(op.id, v.text) ? v : null; };

  const grouped = (ops) => {
    const out = new Map();
    for (const op of ops) if (op.group) out.set(op.group, [...(out.get(op.group) ?? []), op]);
    return out;
  };

  function groupFinalFits(ops) {
    const texts = new Map();
    let total = 0, nonEmpty = 0;
    for (const [id, l] of s.lines) { texts.set(id, l.text); total += l.text.length; if (l.text.trim()) nonEmpty += 1; }
    for (const op of ops) {
      if (op.op === 'del') {
        const old = texts.get(op.id);
        if (old !== undefined) { texts.delete(op.id); total -= old.length; if (old.trim()) nonEmpty -= 1; }
        continue;
      }
      const v = cleanValue(op.value);
      if (!v) return false;
      const old = texts.get(op.id);
      if (old === undefined) { if (v.text.trim()) nonEmpty += 1; }
      else {
        total -= old.length;
        if (old.trim() && !v.text.trim()) nonEmpty -= 1;
        else if (!old.trim() && v.text.trim()) nonEmpty += 1;
      }
      texts.set(op.id, v.text);
      total += v.text.length;
    }
    return texts.size <= LINES_MAX && nonEmpty <= NONEMPTY_MAX && total <= TOTAL_MAX;
  }
  const place = (id, anchor, hasAnchor) => {
    s.order = s.order.filter((x) => x !== id);
    const i = anchor === null ? -1 : s.order.indexOf(anchor);
    if (hasAnchor && anchor === null) s.order.unshift(id);
    else if (i < 0) s.order.push(id);
    else s.order.splice(i + 1, 0, id);
  };

  function judge(op) {
    const l = s.lines.get(op.id);
    if (op.op === 'del') return !l || op.base === l.token ? 'ok' : 'conflict';
    const v = valueOf(op);
    if (!v) return 'invalid';
    if (!l) return op.base === null ? 'ok' : 'gone';
    if (l.recent.includes(op.write)) return tokenOf(v) === l.token ? 'ok' : 'landed';
    return tokenOf(v) === l.token || op.base === l.token ? 'ok' : 'conflict';
  }

  function apply(op, skipFits = false) {
    const l = s.lines.get(op.id);
    if (op.op === 'del') {
      if (!l) return { id: op.id, status: 'ok', rev: s.rev };
      if (op.base !== l.token) return { ...current(l, 'conflict'), after: prevOf(op.id) };
      s.lines.delete(op.id);
      s.order = s.order.filter((x) => x !== op.id);
      s.rev += 1;
      changed(op.id);
      return { id: op.id, status: 'ok', rev: s.rev };
    }
    const v = skipFits ? cleanValue(op.value) : valueOf(op);
    if (!v) return l ? current(l, 'invalid') : { id: op.id, status: 'invalid' };
    if (!l) {
      if (op.base !== null) return { id: op.id, status: 'gone' };
      const nl = { id: op.id, ...v, token: tokenOf(v), rev: ++s.rev, w: '', recent: [] };
      remember(nl, op.write);
      s.lines.set(op.id, nl);
      place(op.id, op.after ?? null, 'after' in op);
      changed(op.id);
      return current(nl, 'ok');
    }
    if (l.recent.includes(op.write)) return current(l, tokenOf(v) === l.token ? 'ok' : 'landed');
    if (tokenOf(v) === l.token) { remember(l, op.write); return current(l, 'ok'); }
    if (op.base !== l.token) return current(l, 'conflict');
    Object.assign(l, v, { token: tokenOf(v), rev: ++s.rev });
    remember(l, op.write);
    changed(op.id);
    return current(l, 'ok');
  }

  return {
    state: s,
    post(body) {
      if (!wellFormed(body)) return { status: 400, data: { ok: false, error: '메모 형식이 올바르지 않습니다.' } };
      const resent = new Set(body.memo_lines.filter((op) => op.group && s.lines.get(op.id)?.recent.includes(op.write)).map((op) => op.group));
      const failed = new Set();
      for (const op of body.memo_lines) if (op.group && !resent.has(op.group) && ['conflict', 'gone', 'invalid'].includes(judge(op))) failed.add(op.group);
      for (const [group, members] of grouped(body.memo_lines)) {
        if (failed.has(group) || resent.has(group)) continue;
        if (!groupFinalFits(members)) failed.add(group);
      }
      const results = body.memo_lines.map((op) => {
        if (!op.group || !failed.has(op.group)) {
          if (op.op === 'put' && op.group && resent.has(op.group) && !s.lines.has(op.id)) return { id: op.id, status: 'gone' };
          return apply(op, !!op.group && !resent.has(op.group));
        }
        const alone = judge(op);
        const l = s.lines.get(op.id);
        const status = alone === 'ok' || alone === 'landed' ? 'pending' : alone;
        return l ? { ...current(l, status), after: prevOf(op.id), group_failed: true } : { id: op.id, status, group_failed: true };
      });
      return { status: 200, data: { ok: true, session_id: body.session_id, memo_rev: s.rev, results } };
    },
    read() {
      return { memo_rev: s.rev, memo_lines: s.order.map((id) => { const l = s.lines.get(id); return { id, value: view(l), token: l.token, rev: l.rev }; }) };
    },
    blocks() {
      return s.order.map((id) => s.lines.get(id)).filter((l) => l.text.trim())
        .map((l) => ({ id: l.id, text: l.text, clock_ts: l.clock_ts, audio_sec: l.audio_sec, source: l.source, updated_ts: l.clock_ts }));
    },
    mergeOutside(rows = []) {
      for (const b of rows) {
        if (!b || typeof b.id !== 'string' || s.lines.has(b.id) || !String(b.text ?? '').trim()) continue;
        s.lines.set(b.id, lineOf(b, ++s.rev));
        s.order.push(b.id);
        changed(b.id);
      }
    },
    takeEvents() { return s.events.splice(0); },
  };
}

const memoRead = (blocks = []) => memoStore(blocks).read();

module.exports = { memoStore, memoRead, tokenOf };

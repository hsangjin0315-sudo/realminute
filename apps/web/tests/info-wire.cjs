const crypto = require('node:crypto');

const canonical = (v) => (v && typeof v === 'object'
  ? `{${Object.keys(v).sort().map((k) => `${JSON.stringify(k)}:${canonical(v[k])}`).join(',')}}`
  : JSON.stringify(v));
const token = (v) => crypto.createHash('sha256').update(canonical(v)).digest('hex').slice(0, 16);

function units(record) {
  const s = record.session;
  return {
    title: s.title ?? '', venue: s.venue ?? '', agenda: s.agenda ?? '',
    meeting_purpose: s.meeting_purpose || 'auto', author_model: s.author_model || 'spark',
    participants: { text: record.participants ?? '', status: s.participants_status ?? '' },
    project: { project: s.project ?? '', project_source: s.project_source ?? '', project_id: s.project_id ?? '' },
  };
}

function readInfo(record) {
  const all = units(record);
  return { info: Object.fromEntries(Object.entries(all).map(([u, value]) => [u, { value, token: token(value) }])), info_rev: token(all) };
}

function store(record, unit, value) {
  const s = record.session;
  if (unit === 'participants') { record.participants = value.text; s.participants_status = value.status; }
  else if (unit === 'project') Object.assign(s, value);
  else s[unit] = typeof value === 'string' ? value.trim() : value;
}

function applyCas(record, body) {
  const before = readInfo(record).info_rev;
  const results = {};
  for (const [unit, entry] of Object.entries(body.info_cas)) {
    const current = units(record)[unit];
    if (canonical(entry.value) !== canonical(current)) {
      if (entry.base !== token(current)) {
        results[unit] = { status: 'conflict', value: current, token: token(current) };
        continue;
      }
      store(record, unit, entry.value);
    }
    const now = units(record)[unit];
    results[unit] = { status: 'ok', value: now, token: token(now) };
  }
  return { ok: true, session_id: body.session_id, info_results: results, info_rev: readInfo(record).info_rev, info_rev_before: before };
}

// Chrome's order for a Korean syllable: compositionstart, then compositionupdate + input (isComposing) per step,
// and compositionend after the committing input.
async function compose(page, phase, text) {
  await page.evaluate(([phase, text]) => {
    const el = document.activeElement;
    if (phase === 'start') {
      window.__ime = { at: el.selectionStart, len: 0 };
      el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
    }
    const ime = window.__ime;
    const next = el.value.slice(0, ime.at) + text + el.value.slice(ime.at + ime.len);
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set.call(el, next);
    ime.len = text.length;
    el.setSelectionRange(ime.at + text.length, ime.at + text.length);
    el.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: text }));
    el.dispatchEvent(new InputEvent('input', { bubbles: true, data: text, inputType: 'insertCompositionText', isComposing: true }));
    if (phase === 'end') {
      el.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: text }));
      window.__ime = null;
    }
  }, [phase, text]);
}

module.exports = { readInfo, applyCas, units, compose };

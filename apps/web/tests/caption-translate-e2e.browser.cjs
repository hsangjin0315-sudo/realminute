const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const path = require("node:path");
const { chromium } = require("playwright");
const CAPTION = '[data-caption-panel="live"]';
const MARKER = "합성자막";
const EN_PREFIX = "EN:";
const KO_PREFIX = "KO:";
const DEGRADED = "일부 구간의 번역이 지연되고 있습니다. 원문 자막과 녹음은 계속됩니다.";
const HALTED = "번역 한도 또는 연결 문제로 번역을 중단했습니다. 원문 자막과 녹음은 계속됩니다.";
const VIEWER_IDENTITY = { "X-Synthetic-Identity": "caption-viewer@example.com" };
const REFERENCE = [
  "새벼리 글로벌사업팀 주간업무공유 매출 12,500,000원 목표 달성률 87퍼센트",
  "계약금 3천만원은 2026년 11월 27일 오후 3시에 example.com 경유로 송금합니다",
  "김지훈 매니저가 승인하지 않으면 배포하지 않습니다",
  "박서연 리드가 QA를 책임지고 결과를 example.com에 올립니다",
  "할인율 15퍼센트 적용 후 42,500원 재고 1,200개",
  "다음 회의는 12월 3일 오전 10시 30분이므로 늦지 않습니다"
];
const EXPECTED = [
  ["12,500,000", "87"],
  ["3천만원", "2026", "11월 27일", "3시", "example.com"],
  ["김지훈", "승인하지 않으면", "배포하지 않습니다"],
  ["박서연", "책임지고", "example.com"],
  ["15", "42,500", "1,200"],
  ["12월 3일", "10시 30분", "늦지 않습니다"]
];
const PY = `import importlib.util
import json
import re
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from urllib.parse import urlparse
spec = importlib.util.spec_from_file_location("cbh", "server/tests/caption_results_browser_host.py")
cbh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cbh)
from realminute import web
from realminute.caption_input import CaptionInputReceiver
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.caption_translate import CaptionTranslator
from realminute.caption_translate import DeepLTextClient
from realminute.caption_translate import TranslationBudget
from realminute.caption_translate import TranslationJob
from realminute.caption_translate import TranslationJobKey
from realminute.caption_translate import initialize_translation_ledger
from realminute.recording import RecordingServer
guard = threading.Lock()
deepl = {"calls": 0, "seen": [], "delay": 0.2, "plan": [], "billed": 0, "freeze_finals": False}
emit_final = {}
emit_partial = {}
inject_seq = {"next": 9001}
class DeepLHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def _write(self, code, value):
        body = json.dumps(value).encode("utf-8")
        self.send_response(int(code))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/v3/languages":
            self._write(200, [{"language": "KO", "name": "Korean"}, {"language": "EN", "name": "English"}])
            return
        self._write(404, {"ok": False})
    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/v2/translate":
            self._write(404, {"ok": False})
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {}
        texts = data.get("text") or []
        first = texts[0] if isinstance(texts, list) and len(texts) > 0 else ""
        if not isinstance(first, str) or not first:
            self._write(400, {"ok": False})
            return
        target = data.get("target_lang") or "EN-US"
        source = data.get("source_lang")
        with guard:
            deepl["calls"] += 1
            plan = list(deepl["plan"])
            fault = plan.pop(0) if len(plan) > 0 else "ok"
            deepl["plan"] = plan
            delay = float(deepl["delay"])
        if fault == "429":
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "0.05")
            self.end_headers()
            try:
                self.wfile.write(b"{}")
            except Exception:
                pass
            return
        if fault == "500":
            self._write(500, {"ok": False})
            return
        if fault == "456":
            self._write(456, {"ok": False})
            return
        if fault == "timeout":
            time.sleep(2.6)
        else:
            time.sleep(delay)
        prefix = "EN:" if str(target).upper().startswith("EN") else "KO:"
        out = prefix + first
        detected = source if isinstance(source, str) and len(source) > 0 else "EN"
        with guard:
            deepl["seen"].append({"target": target, "source": source, "text": first})
            deepl["billed"] += len(first)
        self._write(200, {"translations": [{"text": out, "detected_source_language": detected, "billed_characters": len(first)}]})
class _Server(ThreadingHTTPServer):
    request_queue_size = 64
deepl_server = _Server(("127.0.0.1", 0), DeepLHandler)
deepl_port = int(deepl_server.server_address[1])
threading.Thread(target=deepl_server.serve_forever, daemon=True).start()
work = tempfile.mkdtemp(prefix="caption-e2e-")
ledger_path = str(Path(work) / "budget.json")
initialize_translation_ledger(ledger_path, cap_chars=1000000, per_meeting_cap_chars=500000)
budget = TranslationBudget(ledger_path)
client = DeepLTextClient("synthetic-key", base_url="http://127.0.0.1:" + str(deepl_port))
translator = CaptionTranslator(client, budget=budget, queue_max=4, job_deadline_sec=1.8, retry_backoff_sec=0.05, max_retries=1)
backend = RecordingServer("127.0.0.1", 0, Path(work) / "rec", bind=False)
backend.caption_input = CaptionInputReceiver(provider=cbh.FakeProvider(cbh.Script), translator=translator)
origin_publish = CaptionInputReceiver._publish
def patched_publish(self, key, segment):
    stamp = time.monotonic()
    ok = origin_publish(self, key, segment)
    try:
        tag = str(key.run) + ":" + str(int(segment.id)) + ":" + str(int(segment.revision))
        with guard:
            if segment.kind == "final":
                emit_final[tag] = stamp
            else:
                emit_partial[tag] = stamp
    except Exception:
        pass
    return ok
CaptionInputReceiver._publish = patched_publish
origin_script_call = cbh.Script.__call__
def patched_script_call(self, emit, frame, deadline):
    with guard:
        frozen = bool(deepl.get("freeze_finals"))
    pending = getattr(self, "override_texts", None) or []
    if not pending and frozen:
        with self.lock:
            ident = self.next_id
            self.rev += 1
            rev = self.rev
        span = max(1, int(len(frame.pcm) / 2))
        start = frame.sample_offset
        emit(Segment(id=SegmentId(ident), revision=SegmentRevision(rev), kind="partial", text=f"{cbh.MARKER}진행-{ident}-{rev}", first_seq=frame.seq, last_seq=frame.seq, start_sample=start, end_sample=start + span))
        return True
    if not pending:
        return origin_script_call(self, emit, frame, deadline)
    current = pending[0]
    with self.lock:
        ident = self.next_id
        self.rev += 1
        rev = self.rev
    span = max(1, int(len(frame.pcm) / 2))
    start = frame.sample_offset
    emit(Segment(id=SegmentId(ident), revision=SegmentRevision(rev), kind="partial", text=current, first_seq=frame.seq, last_seq=frame.seq, start_sample=start, end_sample=start + span))
    if frame.seq % 4 == 3:
        emit_now = False
        with self.lock:
            if ident == self.next_id:
                self.next_id += 1
                self.rev = 0
                emit_now = True
        if emit_now:
            pending.pop(0)
            emit(Segment(id=SegmentId(ident), revision=SegmentRevision(rev), kind="final", text=current, first_seq=frame.seq, last_seq=frame.seq, start_sample=start, end_sample=start + span))
    return True
cbh.Script.__call__ = patched_script_call
class E2EHost(cbh.Host):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/clock":
            self._write_json(200, time.monotonic() * 1000)
            return
        if parsed.path == "/deepl-state":
            with guard:
                payload = {"calls": deepl["calls"], "seen": list(deepl["seen"]), "billed": deepl["billed"], "delay": deepl["delay"], "plan": list(deepl["plan"])}
            self._write_json(200, payload)
            return
        if parsed.path == "/translation-state":
            with guard:
                finals = dict(emit_final)
                partials = dict(emit_partial)
            try:
                metrics = translator.metrics()
            except Exception:
                metrics = {}
            try:
                ledger_view = json.loads(Path(ledger_path).read_text(encoding="utf-8"))
            except Exception:
                ledger_view = {}
            self._write_json(200, {"finals": finals, "partials": partials, "metrics": metrics, "ledger": ledger_view, "ledger_path": ledger_path})
            return
        cbh.Host.do_GET(self)
    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/deepl-control":
            length = int(self.headers.get("Content-Length", "0") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            with guard:
                if "delay" in data:
                    deepl["delay"] = float(data["delay"])
                if "plan" in data:
                    deepl["plan"] = list(data["plan"])
                if "freeze_finals" in data:
                    deepl["freeze_finals"] = bool(data["freeze_finals"])
            self._write_json(200, {"ok": True})
            return
        if parsed.path == "/inject-final":
            length = int(self.headers.get("Content-Length", "0") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            text = data.get("text") or ""
            tokens = backend.caption_input.run_tokens()
            if not isinstance(text, str) or not text or len(tokens) == 0:
                self._write_json(400, {"ok": False})
                return
            token = tokens[0]
            with backend.caption_input._lock:
                cap = backend.caption_input._caps.get(token)
                if cap is None or cap.stream is None:
                    queued = False
                else:
                    script_obj = getattr(cap.stream, "_script", None)
                    if script_obj is None:
                        queued = False
                    else:
                        texts = getattr(script_obj, "override_texts", None)
                        if texts is None:
                            script_obj.override_texts = []
                            texts = script_obj.override_texts
                        texts.append(text)
                        queued = True
            if not queued:
                self._write_json(409, {"ok": False})
                return
            deadline = time.monotonic() + 12.0
            got = None
            while time.monotonic() < deadline:
                with backend.caption_input._lock:
                    cap_check = backend.caption_input._caps.get(token)
                    finals = list(cap_check.results._finals) if cap_check is not None else []
                for known, _at in finals:
                    if known.text == text:
                        got = int(known.id)
                        break
                if got is not None:
                    break
                time.sleep(0.05)
            if got is None:
                self._write_json(504, {"ok": False})
                return
            self._write_json(200, {"ok": True, "id": got})
            return
        if parsed.path == "/inject-translation":
            length = int(self.headers.get("Content-Length", "0") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            text = data.get("text") or "probe"
            speech = data.get("speech_language") or "ko"
            target = data.get("target_language") or "en"
            with guard:
                inject_seq["next"] += 1
                num = int(inject_seq["next"])
            holder = {}
            done = threading.Event()
            def cb(outcome):
                holder["outcome"] = {"status": outcome.status, "text": outcome.text, "reason": outcome.reason, "run_status": outcome.run_status, "latency_ms": outcome.latency_ms, "billed": outcome.billed_chars}
                done.set()
            job = TranslationJob(key=TranslationJobKey(incarnation="probe", run="probe-run", segment_id=num, segment_revision=1, target_language=target, generation=1), session_id="probe-session", speech_language=speech, text=text, enqueued_mono=time.monotonic())
            translator.submit(job, cb)
            if not done.wait(timeout=8.0):
                self._write_json(504, {"ok": False})
                return
            with guard:
                seen = list(deepl["seen"])
            tail = seen[len(seen) - 1] if len(seen) > 0 else None
            self._write_json(200, {"ok": True, "outcome": holder.get("outcome"), "seen_tail": tail})
            return
        if parsed.path == "/verify":
            length = int(self.headers.get("Content-Length", "0") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            session = web._MEET_BACKEND.session_manager.get_session(data["sid"])
            decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(session.audio_path), "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1"], capture_output=True, timeout=20, check=True).stdout
            count = int(len(decoded) / 2)
            values = struct.unpack("<" + str(count) + "h", decoded) if count > 0 else []
            marker = cbh.MARKER.encode("utf-8")
            probes = [marker]
            for item in ["새벼리 글로벌사업팀", "12,500,000", "김지훈", "박서연", "42,500", "EN:합성자막", "KO:합성자막"]:
                probes.append(item.encode("utf-8"))
            leftovers = []
            translation_leftovers = []
            transcripts = []
            for found in sorted(session.session_dir.rglob("*")):
                if not found.is_file():
                    continue
                name = found.name
                if re.search("transcript|minutes", name, re.IGNORECASE):
                    transcripts.append(name)
                try:
                    blob = found.read_bytes()
                except OSError:
                    continue
                if marker in blob and name not in leftovers:
                    leftovers.append(name)
                for probe in probes:
                    if probe in blob and name not in translation_leftovers:
                        translation_leftovers.append(name)
                        break
            try:
                ledger_blob = Path(ledger_path).read_bytes()
                ledger_text_found = False
                for probe in probes:
                    if probe in ledger_blob:
                        ledger_text_found = True
                        break
                ledger_data = json.loads(ledger_blob.decode("utf-8"))
                ledger_requests = int(ledger_data.get("requests") or 0)
                ledger_retries = int(ledger_data.get("retries") or 0)
                ledger_reserved = int(ledger_data.get("reserved_chars") or 0)
            except Exception:
                ledger_text_found = True
                ledger_requests = -1
                ledger_retries = -1
                ledger_reserved = -1
            try:
                metrics = translator.metrics()
            except Exception:
                metrics = {}
            with guard:
                deepl_calls = deepl["calls"]
                deepl_billed = deepl["billed"]
            self._write_json(200, {"seconds": len(values) / 16000, "peak": max([abs(v) for v in values] or [0]), "chunks": session.chunks_received, "status": session.status, "leftovers": leftovers, "transcripts": transcripts, "translation_leftovers": translation_leftovers, "ledger_text_found": ledger_text_found, "ledger_requests": ledger_requests, "ledger_retries": ledger_retries, "ledger_reserved": ledger_reserved, "deepl_calls": deepl_calls, "deepl_billed": deepl_billed, "translator_metrics": metrics})
            return
        cbh.Host.do_POST(self)
web._MEET_BACKEND = backend
web.configure(identity=cbh.test_identity, photos=SimpleNamespace(list_photos=lambda directory: []))
server = _Server(("127.0.0.1", 0), E2EHost)
signal.signal(signal.SIGTERM, lambda *args: threading.Thread(target=server.shutdown, daemon=True).start())
print(json.dumps({"port": server.server_address[1], "deepl_port": deepl_port}), flush=True)
try:
    server.serve_forever()
finally:
    server.server_close()
    backend.shutdown()
    try:
        translator.shutdown()
    except Exception:
        pass
    try:
        deepl_server.shutdown()
    except Exception:
        pass
`;
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
function quantile(values, q) {
  const sorted = values.slice().sort((a, b) => a - b);
  if (sorted.length === 0) return 0;
  const pos = (sorted.length - 1) * q;
  const base = Math.floor(pos);
  const rest = pos - base;
  if (sorted[base + 1] === undefined) return sorted[base];
  return sorted[base] + (sorted[base + 1] - sorted[base]) * rest;
}
function translatedIds(text, prefix) {
  const ids = [];
  const lines = text.split("\n");
  for (const line of lines) {
    if (!line.includes(prefix)) continue;
    const re = new RegExp("확정-(\\d+)", "g");
    let m = re.exec(line);
    while (m !== null) {
      const id = parseInt(m[1], 10);
      if (ids.indexOf(id) === -1) ids.push(id);
      m = re.exec(line);
    }
  }
  return ids.sort((a, b) => a - b);
}
function emitForId(finals, id) {
  let best = null;
  for (const key of Object.keys(finals)) {
    const parts = key.split(":");
    if (parts.length === 3 && parseInt(parts[1], 10) === id) best = finals[key];
  }
  return best;
}
function partialKeyInText(text) {
  const lines = text.split("\n");
  for (const line of lines) {
    if (!line.includes("진행-")) continue;
    const m = new RegExp("진행-(\\d+)-(\\d+)").exec(line);
    if (m !== null) return m[1] + ":" + m[2];
  }
  return null;
}
function emitForPartialKey(partials, pair) {
  for (const key of Object.keys(partials)) {
    const parts = key.split(":");
    if (parts.length === 3 && (parts[1] + ":" + parts[2]) === pair) return partials[key];
  }
  return null;
}
async function getJson(url, headers) {
  const response = await fetch(url, { headers });
  return response.json();
}
async function fixtureClockOffsetLowerBound(base) {
  let shortest = Infinity;
  let offset;
  for (let i = 0; i < 5; i++) {
    const before = performance.now();
    const fixtureMs = await getJson(base + "/clock");
    const roundTrip = performance.now() - before;
    if (roundTrip < shortest) {
      shortest = roundTrip;
      offset = before - fixtureMs;
    }
  }
  return offset;
}
async function postJson(url, body, headers) {
  const response = await fetch(url, {
    method: "POST",
    headers: Object.assign({ "Content-Type": "application/json" }, headers),
    body: JSON.stringify(body)
  });
  return { status: response.status, data: await response.json() };
}
async function waitUntil(fn, timeout, interval) {
  const deadline = performance.now() + timeout;
  while (performance.now() < deadline) {
    const latest = await fn();
    if (latest) return latest;
    await sleep(interval);
  }
  throw new Error("wait timed out");
}
async function injectFinal(base, text) {
  for (let attempt = 0; attempt < 3; attempt++) {
    const res = await postJson(base + "/inject-final", { text });
    if (res.status === 200 && res.data.ok) return res.data;
    await sleep(500);
  }
  return null;
}
async function main() {
  const repo = path.resolve(__dirname, "../../..");
  const host = spawn("python3", ["-c", PY, "apps/web/dist"], {
    cwd: repo,
    env: { ...process.env, PYTHONPATH: path.join(repo, "server/src"), PYTHONDONTWRITEBYTECODE: "1", MINUTES_PRETRANSCRIBE: "0" },
    stdio: ["ignore", "pipe", "inherit"]
  });
  const exited = once(host, "exit");
  let browser;
  const pages = [];
  try {
    let line = "";
    for await (const part of host.stdout) {
      line += part;
      if (line.includes("\n")) break;
    }
    const ports = JSON.parse(line);
    const base = "http://127.0.0.1:" + ports.port;
    const fixtureOffset = await fixtureClockOffsetLowerBound(base);
    const postControl = (body) => postJson(base + "/deepl-control", body);
    const deeplState = () => getJson(base + "/deepl-state");
    const translationState = () => getJson(base + "/translation-state");
    const viewerCaptions = (sid) => fetch(base + "/api/meetings/session?id=" + encodeURIComponent(sid) + "&part=captions", { headers: VIEWER_IDENTITY }).then((r) => r.json());
    browser = await chromium.launch({ headless: true, args: ["--no-sandbox", "--disable-audio-output"] });
    const recorder = await browser.newPage({ viewport: { width: 390, height: 664 } });
    await recorder.addInitScript(() => localStorage.setItem("rm-caption-stream-enabled-v1", "1"));
    pages.push(recorder);
    const errors = [];
    recorder.on("pageerror", (error) => errors.push(error.message));
    await recorder.goto(base);
    await recorder.getByRole("button", { name: "새 회의" }).click();
    const start = recorder.locator("[data-record-start]");
    await start.waitFor();
    const sid = await recorder.locator("[data-note-sid]").getAttribute("data-note-sid");
    assert.ok(sid);
    await start.click();
    await recorder.locator(CAPTION).getByText(MARKER, { exact: false }).first().waitFor({ timeout: 12000 });
    const pickLang = async (code) => {
      await recorder.getByRole("button", { name: /^자막 번역 언어/ }).click();
      await recorder.getByLabel("번역 언어 검색").fill(code);
      await recorder.locator(`button[data-lang-code="${code}"]`).click();
    };
    const picker = recorder.getByRole("button", { name: /^자막 번역 언어/ });
    await picker.waitFor({ timeout: 8000 });
    await pickLang("en");
    await recorder.locator(CAPTION).getByText(EN_PREFIX, { exact: false }).first().waitFor({ timeout: 20000 });
    const seenDom = {};
    const domOrder = [];
    const latencies = await waitUntil(async () => {
      const text = await recorder.locator(CAPTION).innerText();
      const state = await translationState();
      const finals = state.finals || {};
      for (const id of translatedIds(text, EN_PREFIX)) {
        if (seenDom[id] === undefined) {
          seenDom[id] = performance.now();
          domOrder.push(id);
        }
      }
      if (domOrder.length >= 5) {
        const out = [];
        for (const id of domOrder) {
          const emit = emitForId(finals, id);
          if (emit === null) return null;
          out.push(seenDom[id] - (emit * 1000 + fixtureOffset));
        }
        return out;
      }
      return null;
    }, 60000, 250);
    for (const d of latencies) assert.ok(d > -250);
    const latencyP50 = quantile(latencies, 0.5);
    const latencyP95 = quantile(latencies, 0.95);
    assert.ok(latencyP95 <= 1500, "p95 " + latencyP95);
    const partialSeen = {};
    const partialDeadline = performance.now() + 10000;
    while (performance.now() < partialDeadline && Object.keys(partialSeen).length < 5) {
      const text = await recorder.locator(CAPTION).innerText();
      const pkey = partialKeyInText(text);
      if (pkey !== null && partialSeen[pkey] === undefined) partialSeen[pkey] = performance.now();
      await sleep(120);
    }
    const partialState = await translationState();
    const partialLatencies = [];
    for (const pkey of Object.keys(partialSeen)) {
      const emit = emitForPartialKey(partialState.partials || {}, pkey);
      if (emit !== null) partialLatencies.push(partialSeen[pkey] - (emit * 1000 + fixtureOffset));
    }
    const partialP50 = quantile(partialLatencies, 0.5);
    const partialP95 = quantile(partialLatencies, 0.95);
    const observed = {};
    const pollDeadline = performance.now() + 12000;
    while (performance.now() < pollDeadline) {
      const snap = await viewerCaptions(sid);
      const finals = (snap.captions && snap.captions.finals) || [];
      for (const f of finals) {
        const status = (f.translation && f.translation.status) || "none";
        if (observed[f.id] !== "translated") observed[f.id] = status;
      }
      await sleep(300);
    }
    const settleDeadline = performance.now() + 10000;
    let settled = false;
    while (!settled && performance.now() < settleDeadline) {
      settled = true;
      for (const id of Object.keys(observed)) {
        if (observed[id] !== "translated") settled = false;
      }
      if (!settled) {
        await sleep(300);
        const snap = await viewerCaptions(sid);
        const finals = (snap.captions && snap.captions.finals) || [];
        for (const f of finals) {
          const status = (f.translation && f.translation.status) || "none";
          if (observed[f.id] !== "translated") observed[f.id] = status;
        }
      }
    }
    const emittedNow = await translationState();
    const emittedIds = Object.keys(emittedNow.finals || {}).map((k) => parseInt(k.split(":")[1], 10)).sort((a, b) => a - b);
    assert.ok(emittedIds.length >= 5);
    for (let i = 1; i <= emittedIds[emittedIds.length - 1]; i++) {
      assert.ok(emittedIds.indexOf(i) !== -1, "gap at " + i);
    }
    let omission = 0;
    for (const id of Object.keys(observed)) {
      if (observed[id] !== "translated") omission += 1;
    }
    assert.equal(omission, 0);
    const omissionDenominator = Object.keys(observed).length;
    const resyncViewer = await browser.newPage({ viewport: { width: 390, height: 664 }, extraHTTPHeaders: VIEWER_IDENTITY });
    pages.push(resyncViewer);
    await resyncViewer.goto(base + "/?viewer=1#past-" + sid);
    await resyncViewer.locator(CAPTION).getByText(MARKER, { exact: false }).first().waitFor({ timeout: 20000 });
    const resyncPair = await waitUntil(async () => {
      const snap = await viewerCaptions(sid);
      const ids = ((snap.captions && snap.captions.finals) || []).map((f) => f.id);
      const all = Object.keys((await translationState()).finals || {}).map((k) => parseInt(k.split(":")[1], 10)).sort((a, b) => a - b);
      const latest = all.slice(-3);
      if (ids.length === latest.length && JSON.stringify(ids) === JSON.stringify(latest)) return { ids, latest };
      return null;
    }, 15000, 300);
    const resyncIds = resyncPair.ids;
    const latestThree = resyncPair.latest;
    const koCheck = await postJson(base + "/inject-translation", { text: "source check single", speech_language: "ko", target_language: "en" });
    assert.equal(koCheck.data.outcome.status, "translated");
    assert.equal(koCheck.data.seen_tail && koCheck.data.seen_tail.source, "KO");
    const mixedCheck = await postJson(base + "/inject-translation", { text: "source check mixed", speech_language: "mixed", target_language: "en" });
    assert.equal(mixedCheck.data.outcome.status, "translated");
    assert.ok(!mixedCheck.data.seen_tail.source);
    let meaningErrors = 0;
    for (let i = 0; i < REFERENCE.length; i++) {
      const injected = await injectFinal(base, REFERENCE[i]);
      assert.ok(injected);
      const panel = await waitUntil(async () => {
        const text = await recorder.locator(CAPTION).innerText();
        if (text.includes(EN_PREFIX + REFERENCE[i])) return text;
        return null;
      }, 20000, 250);
      for (const want of EXPECTED[i]) {
        if (!panel.includes(want)) meaningErrors += 1;
        assert.ok(panel.includes(want), want);
      }
    }
    assert.equal(meaningErrors, 0);
    await postControl({ freeze_finals: true });
    await sleep(600);
    const beforeViewers = await deeplState();
    const viewers = [];
    for (let i = 0; i < 5; i++) {
      const v = await browser.newPage({ viewport: { width: 390, height: 664 }, extraHTTPHeaders: VIEWER_IDENTITY });
      pages.push(v);
      viewers.push(v);
      await v.goto(base + "/?viewer=1#past-" + sid);
      await v.locator(CAPTION).getByText(MARKER, { exact: false }).first().waitFor({ timeout: 20000 });
    }
    await viewers[0].reload();
    await viewers[0].locator(CAPTION).getByText(MARKER, { exact: false }).first().waitFor({ timeout: 20000 });
    await sleep(2500);
    const afterViewers = await deeplState();
    assert.equal(afterViewers.calls, beforeViewers.calls);
    assert.equal(afterViewers.billed, beforeViewers.billed);
    await postControl({ freeze_finals: false });
    const billedState = await translationState();
    assert.equal(billedState.metrics.billed_chars, afterViewers.billed);
    const uniqueTexts = {};
    for (const s of afterViewers.seen) uniqueTexts[s.text] = s.text.length;
    let uniqueSum = 0;
    for (const k of Object.keys(uniqueTexts)) uniqueSum += uniqueTexts[k];
    assert.equal(afterViewers.billed, uniqueSum);
    await postControl({ delay: 0.6 });
    await pickLang("ko");
    await recorder.locator(CAPTION).getByText(KO_PREFIX, { exact: false }).first().waitFor({ timeout: 20000 });
    await pickLang("en");
    await recorder.locator(CAPTION).getByText(EN_PREFIX, { exact: false }).first().waitFor({ timeout: 20000 });
    await postControl({ delay: 0.2 });
    await sleep(1500);
    const genPanel = await recorder.locator(CAPTION).innerText();
    assert.ok(genPanel.includes(EN_PREFIX));
    assert.ok(!genPanel.includes(KO_PREFIX));
    const retriesBefore = (await translationState()).metrics.retries;
    await postControl({ plan: ["429"] });
    await waitUntil(async () => {
      const s = await translationState();
      if (s.metrics.retries > retriesBefore) return true;
      return null;
    }, 25000, 250);
    await postControl({ plan: ["500", "500"] });
    await recorder.locator(CAPTION).getByText(DEGRADED, { exact: false }).first().waitFor({ timeout: 25000 });
    await postControl({ plan: ["timeout", "timeout", "timeout", "timeout"] });
    await sleep(3500);
    const degradedPanel = await recorder.locator(CAPTION).innerText();
    assert.ok(degradedPanel.includes(DEGRADED));
    assert.ok(degradedPanel.includes(MARKER));
    await postControl({ plan: ["456"] });
    await recorder.locator(CAPTION).getByText(HALTED, { exact: false }).first().waitFor({ timeout: 25000 });
    await recorder.getByRole("button", { name: primaryFinish, exact: true }).click();
    const stopDone = recorder.waitForResponse((response) => response.url().endsWith("/api/meetings/stop") && response.ok());
    const shortGate = recorder.getByRole("group", { name: "짧은 녹음 확인" }).getByRole("button", { name: "회의록 만들기" });
    await recorder.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    await Promise.race([stopDone, shortGate.waitFor().then(() => shortGate.click())]);
    await stopDone;
    const verified = await postJson(base + "/verify", { sid });
    assert.equal(verified.data.status, "completed");
    assert.ok(verified.data.seconds > 3, JSON.stringify(verified.data));
    assert.ok(verified.data.peak > 1000, JSON.stringify(verified.data));
    assert.deepEqual(verified.data.leftovers, []);
    assert.deepEqual(verified.data.translation_leftovers, []);
    assert.equal(verified.data.ledger_text_found, false);
    const storage = await recorder.evaluate(async () => {
      const values = [];
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        values.push(key + "=" + (key ? localStorage.getItem(key) : ""));
      }
      const dbs = await indexedDB.databases();
      const stores = [];
      for (const info of dbs) {
        const db = await new Promise((resolve, reject) => {
          const request = indexedDB.open(info.name);
          request.onsuccess = () => resolve(request.result);
          request.onerror = () => reject(request.error);
        });
        for (const name of db.objectStoreNames) {
          const records = await new Promise((resolve, reject) => {
            const tx = db.transaction(name, "readonly");
            const query = tx.objectStore(name).getAll();
            query.onsuccess = () => resolve(query.result);
            query.onerror = () => reject(query.error);
          });
          for (const record of records) {
            for (const value of Object.values(record)) {
              if (typeof value === "string") stores.push(value);
            }
          }
        }
        db.close();
      }
      return { keys: values, stores };
    });
    const haystack = storage.keys.join("\n") + "\n" + storage.stores.join("\n");
    assert.ok(!haystack.includes(MARKER));
    for (const ref of REFERENCE) assert.ok(!haystack.includes(ref));
    const finalMetrics = await translationState();
    const finalDeepl = await deeplState();
    console.log(JSON.stringify({
      e2e: "passed",
      latency_ms: { p50: Math.round(latencyP50), p95: Math.round(latencyP95), samples: latencies.length },
      partial_ms: { p50: Math.round(partialP50), p95: Math.round(partialP95), samples: partialLatencies.length },
      omission: { unexpected: omission, denominator: omissionDenominator },
      resync: { window: resyncIds, latest: latestThree },
      meaning: { errors: meaningErrors, refs: REFERENCE.length },
      billing: { deepl_calls: finalDeepl.calls, billed_chars: finalDeepl.billed, translator_billed: finalMetrics.metrics.billed_chars, retries: finalMetrics.metrics.retries, unique_sum: uniqueSum },
      recording: { status: verified.data.status, seconds: verified.data.seconds, chunks: verified.data.chunks, peak: verified.data.peak, translation_leftovers: verified.data.translation_leftovers, ledger_requests: verified.data.ledger_requests, ledger_retries: verified.data.ledger_retries, ledger_reserved: verified.data.ledger_reserved },
      viewers: 5,
      port: ports.port
    }));
    assert.deepEqual(errors, []);
  } finally {
    if (browser) {
      try { await browser.close(); } catch (e) {}
    }
    if (host.exitCode === null && host.signalCode === null) host.kill("SIGTERM");
    const terminate = setTimeout(() => host.kill("SIGKILL"), 5000);
    const result = await exited;
    clearTimeout(terminate);
    console.log("Owned caption e2e host exited", host.pid, result[0], result[1]);
    assert.equal(result[0], 0);
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });

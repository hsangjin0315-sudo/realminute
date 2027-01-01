from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
import time
from typing import Callable
from urllib.parse import quote

from realminute.ai import catalog, send as sending
from realminute.desktop_authoring import MAX_OUTPUT_TOKENS, MAX_RESPONSE_BYTES, AuthoringError

log = logging.getLogger(__name__)

CHOICE_ID = "local"
CHOICE_NAME = catalog.ENGINES[CHOICE_ID].name
SENDS_TO: tuple[str, ...] = ()

CONNECT_SECONDS = 10
TOTAL_SECONDS = 1800
# First release whose /api/chat honours truncate=false; older ones ignore it and cut the prompt.
OLLAMA_MIN_VERSION = (0, 12, 6)

# Address literals only: a name such as localhost can be pointed anywhere.
_LOOPBACK_URL = re.compile(r"http://(?:(127\.0\.0\.1)|\[(::1)\]):([0-9]{1,5})/?")

_MESSAGES = {
    "address": "로컬 AI 주소는 http://127.0.0.1:포트 또는 http://[::1]:포트만 쓸 수 있습니다.",
    "remote": "바깥 서버에서 도는 cloud 모델은 로컬 AI로 쓸 수 없습니다. 내려받은 모델을 고르세요.",
    "key": "API 키를 요구하는 로컬 모델 서버는 쓸 수 없습니다. 키 없이 실행하세요.",
    "unsupported": "긴 글을 잘라내지 않는지 확인할 수 없는 로컬 모델 서버입니다. "
                   "Ollama 0.12.6 이상이나 최신 llama.cpp 서버를 쓰세요.",
    "network": "로컬 AI에 연결하지 못했습니다. 모델 서버가 켜져 있는지 확인하세요.",
    "model": "로컬 AI에서 모델을 찾지 못했습니다. 모델 이름을 확인하세요.",
    "too_long": "회의가 로컬 AI의 입력 한도보다 깁니다. 모델 서버의 컨텍스트 길이를 늘린 뒤 다시 시도하세요.",
    "timeout": "로컬 AI가 제시간에 응답하지 않았습니다. 다시 시도하세요.",
    "failed": "로컬 AI가 작성하지 못했습니다. 다시 시도하세요.",
    "bad_output": "AI가 회의록 형식이 아닌 글을 돌려줬습니다. 다시 시도하세요.",
}


class LocalAIError(AuthoringError):
    def message_keeping(self, kept: str) -> str:
        return f"AI 작성 실패: {_MESSAGES[self.kind]} {kept}는 남아 있습니다."


def _is_cloud_name(model: str) -> bool:
    _, colon, tag = model.strip().lower().rpartition(":")
    tag = tag.strip()
    return bool(colon) and "/" not in tag and (tag == "cloud" or tag.endswith("-cloud"))


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_kind(status: int, body: bytes) -> str:
    text = body.lower()
    if b"context length" in text or b"context size" in text or b"exceed_context_size" in text:
        return "too_long"
    return "model" if status == 404 else "failed"


@dataclass(frozen=True)
class LocalModel:
    url: str
    model: str

    def __post_init__(self):
        found = _LOOPBACK_URL.fullmatch(self.url)
        if not found or not 0 < int(found.group(3)) < 65536:
            raise LocalAIError("address")
        if not self.model.strip():
            raise LocalAIError("model")
        # Asking Ollama about a cloud name already makes it call out.
        if _is_cloud_name(self.model):
            raise LocalAIError("remote")

    def check(self, should_cancel: Callable[[], bool] = lambda: False) -> None:
        deadline = time.monotonic() + CONNECT_SECONDS
        send = sending.Send(sending.permit(CHOICE_ID, lambda: True), should_cancel)
        if self._llamacpp_context_size(send, deadline) is not None:
            self._count_tokens([{"role": "user", "content": "check"}], send, deadline)

    def complete(self, system: str, material: str, send: sending.Send) -> str:
        send.model = self.model
        try:
            deadline = time.monotonic() + TOTAL_SECONDS
            limit = self._llamacpp_context_size(send, deadline)
            messages = [{"role": "system", "content": system}, {"role": "user", "content": material}]
            if limit is None:
                text = self._ollama(messages, send, deadline)
            else:
                text = self._llamacpp(messages, limit, send, deadline)
            if not isinstance(text, str) or not text.strip():
                raise LocalAIError("bad_output")
            return text
        except LocalAIError as exc:
            log.warning("authoring failed: provider=local kind=%s status=%s", exc.kind, exc.status)
            raise

    def _llamacpp_context_size(self, send, deadline) -> int | None:
        status, body = self._call("GET", f"/props?model={quote(self.model, safe='')}", None,
                                  send, deadline)
        settings = _json(body).get("default_generation_settings")
        if status == 200 and isinstance(settings, dict):
            size = settings.get("n_ctx")
            if type(size) is int and size > 0:
                return size
        if status == 503:
            raise LocalAIError("network", status)
        if status == 401:
            raise LocalAIError("key", status)
        if status == 400 and b"not found" in body:
            raise LocalAIError("model", status)
        status, body = self._call("GET", "/api/version", None, send, deadline)
        version = re.match(r"(\d+)\.(\d+)\.(\d+)", str(_json(body).get("version", "")))
        if status != 200 or not version or tuple(map(int, version.groups())) < OLLAMA_MIN_VERSION:
            raise LocalAIError("unsupported", status)
        status, body = self._call("POST", "/api/show", {"model": self.model}, send, deadline)
        if status != 200:
            raise LocalAIError(_error_kind(status, body), status)
        shown = _json(body)
        if not shown:
            raise LocalAIError("unsupported", status)
        if shown.get("remote_host") or shown.get("remote_model"):
            raise LocalAIError("remote")
        return None

    def _ollama(self, messages, send, deadline):
        status, body = self._call("POST", "/api/chat", {
            "model": self.model, "messages": messages, "stream": False,
            "truncate": False, "shift": False,
            "options": {"num_predict": MAX_OUTPUT_TOKENS},
        }, send, deadline, meeting_text=True)
        if status != 200:
            raise LocalAIError(_error_kind(status, body), status)
        data = _json(body)
        if data.get("remote_host") or data.get("remote_model"):
            raise LocalAIError("remote")
        if data.get("done_reason") == "length":
            raise LocalAIError("too_long")
        message = data.get("message")
        if data.get("done_reason") != "stop" or not isinstance(message, dict):
            raise LocalAIError("bad_output")
        return message.get("content")

    def _count_tokens(self, messages, send, deadline) -> int:
        status, body = self._call("POST", "/v1/chat/completions/input_tokens",
                                  {"model": self.model, "messages": messages}, send, deadline,
                                  meeting_text=True)
        count = _json(body).get("input_tokens")
        if status == 404:
            # Builds without this endpoint may cut the prompt themselves.
            raise LocalAIError("unsupported", status)
        if status != 200 or type(count) is not int:
            raise LocalAIError(_error_kind(status, body), status)
        return count

    def _llamacpp(self, messages, limit, send, deadline):
        if self._count_tokens(messages, send, deadline) >= limit:
            raise LocalAIError("too_long")
        status, body = self._call("POST", "/v1/chat/completions",
                                  {"model": self.model, "messages": messages,
                                   "stream": False, "max_tokens": MAX_OUTPUT_TOKENS},
                                  send, deadline, meeting_text=True)
        if status != 200:
            raise LocalAIError(_error_kind(status, body), status)
        data = _json(body)
        try:
            choice = data["choices"][0]
            reason = choice["finish_reason"]
            used = data["usage"]["total_tokens"]
            text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LocalAIError("bad_output") from None
        # With --context-shift the server drops earlier tokens mid-answer and still says "stop".
        if reason == "length" or (type(used) is int and used >= limit):
            raise LocalAIError("too_long")
        if reason != "stop" or type(used) is not int:
            raise LocalAIError("bad_output")
        return text

    def _call(self, method, path, payload, send, deadline, *, meeting_text=False) -> tuple[int, bytes]:
        try:
            return send.http(
                method, self.url.rstrip("/") + path,
                body=None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"}, seconds=deadline - time.monotonic(),
                connect_seconds=CONNECT_SECONDS, max_bytes=MAX_RESPONSE_BYTES, meeting_text=meeting_text)
        except AuthoringError as exc:
            if exc.kind in ("network", "timeout", "too_long"):
                raise LocalAIError(exc.kind) from None
            raise

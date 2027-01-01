from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Literal

GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
KEY_RE = re.compile(r"[\x21-\x7e]{16,512}")


class KeyRefused(ValueError):
    safe_to_show = True


def verify_gemini_key(key: str) -> None:
    request = urllib.request.Request(GEMINI_MODELS_URL, headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(request, timeout=15):
            pass
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403):
            raise KeyRefused("Google이 이 API 키를 받지 않았습니다. 키를 다시 확인하세요.") from None
        raise KeyRefused(f"API 키를 확인하지 못했습니다 (Google 응답 {exc.code}). 잠시 뒤 다시 시도하세요.") from None
    except OSError:
        raise KeyRefused("Google에 연결하지 못해 API 키를 확인하지 못했습니다. 인터넷 연결을 확인하세요.") from None


class ApiKeys:
    def __init__(self, store, *, shared_pc: bool = False, verify=None) -> None:
        self.store = store
        self.verify = verify or verify_gemini_key
        if shared_pc:
            self.reason = "공용 PC에서는 API 키를 저장하지 않습니다."
        elif store is None:
            self.reason = "이 운영체제의 API 키 저장은 준비 중입니다. 지금은 Windows 설치 앱에서만 됩니다."
        else:
            self.reason = ""

    @property
    def supported(self) -> bool:
        return not self.reason

    def read(self) -> str:
        return (self.store.read() or "") if self.supported else ""

    def status(self) -> dict:
        return {"supported": self.supported, "reason": self.reason, "stored": bool(self.read())}

    def save(self, key: object, *, before_write=lambda: None) -> None:
        if not self.supported:
            raise KeyRefused(self.reason)
        cleaned = key.strip() if isinstance(key, str) else ""
        if not KEY_RE.fullmatch(cleaned):
            raise KeyRefused("API 키 형식을 확인하세요.")
        self.verify(cleaned)
        before_write()
        self.store.write(cleaned)

    def delete(self) -> None:
        if self.store is not None:
            self.store.delete()


@dataclass(frozen=True)
class GeminiKey:
    key: str = field(repr=False)
    voice: bool
    writes: bool
    source: Literal["own", "shared"] = "own"

    def account_value(self) -> str:
        return json.dumps({"key": self.key, "voice": self.voice, "writes": self.writes})


class AccountKeys:
    def __init__(self, open_store, may_hold, verify=None):
        self.open_store = open_store
        self.may_hold = may_hold
        self.verify = verify or verify_gemini_key
        self.lock = threading.Lock()

    def _read(self, store) -> GeminiKey | None:
        raw = store.read() if store is not None else None
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            key, voice, writes = data["key"], data["voice"], data["writes"]
            if isinstance(key, str) and KEY_RE.fullmatch(key) and type(voice) is bool and type(writes) is bool:
                return GeminiKey(key, voice, writes)
        except (ValueError, KeyError, TypeError):
            pass
        raise OSError("Invalid saved Gemini key.")

    def read(self, account: str) -> GeminiKey | None:
        if account and self.may_hold(account):
            return self._read(self.open_store(account))
        return None

    def has_saved_key(self, account: str) -> bool:
        store = self.open_store(account)
        return store is not None and store.read() is not None

    def status(self, account: str) -> dict:
        store = self.open_store(account) if self.may_hold(account) else None
        current = self._read(store)
        return {"supported": store is not None, "stored": current is not None,
                "voice": bool(current and current.voice), "writes": bool(current and current.writes)}

    def save(self, account: str, key: object, *, voice: bool | None, writes: bool | None) -> None:
        store = self.open_store(account) if self.may_hold(account) else None
        if store is None:
            raise KeyRefused("이 계정은 API 키를 저장할 수 없습니다.")
        cleaned = None if key is None else key.strip() if isinstance(key, str) else ""
        if cleaned is not None:
            if not KEY_RE.fullmatch(cleaned):
                raise KeyRefused("API 키 형식을 확인하세요.")
            self.verify(cleaned)
        with self.lock:
            if not self.may_hold(account):
                raise KeyRefused("이 계정은 API 키를 저장할 수 없습니다.")
            previous = self._read(store) if cleaned is None else None
            if cleaned is None and previous is None:
                raise KeyRefused("API 키를 먼저 저장하세요.")
            store.write(GeminiKey(
                cleaned if cleaned is not None else previous.key,
                voice if voice is not None else bool(previous and previous.voice),
                writes if writes is not None else previous is None or previous.writes,
            ).account_value())

    def delete(self, account: str, *, if_allowed: bool = True) -> None:
        with self.lock:
            if if_allowed and not self.may_hold(account):
                raise KeyRefused("이 계정은 API 키를 지울 수 없습니다.")
            store = self.open_store(account)
            if store is not None:
                store.delete()


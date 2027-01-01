from __future__ import annotations

import hmac
import json
import re
import shutil
import sys
from pathlib import Path

from realminute import desktop_ai, desktop_authoring, desktop_cli, desktop_database, local_llm, onboarding, secret_store, solo_wiki, source_model
from realminute.ai import catalog, engines, send
from realminute.authoring_choices import HostAI, clear_default, host_settings, writer_for
from realminute.failure_cause import public_error

LOCAL_AI = catalog.ENGINES["local"].provider
GEMINI_AI = catalog.ENGINES["gemini"].provider

ONBOARDING_SAVE_FAILED = "첫 설정을 저장하지 못했습니다. 저장 폴더의 권한과 남은 용량을 확인하세요."


LOCAL_TRANSCRIPTION = {"ai": {"transcription": {"mode": "local", "provider": "whisper", "model": "ggml-base.bin"}}}


def forget_api_transcription(data, store):
    try:
        use_local_choices(data)
    except (OSError, onboarding.OnboardingCorruptError):
        print("공용 PC의 Google 설정을 지우지 못했습니다. 전사는 이 PC에서 합니다.", file=sys.stderr, flush=True)
    try:
        if store is not None:
            store.delete()
    except OSError:
        print("공용 PC에 저장된 API 키를 지우지 못했습니다. 이번 실행에서는 쓰지 않습니다.", file=sys.stderr, flush=True)


def use_local_choices(data, *, keep_subscription=False):
    state = onboarding.load_onboarding(data)
    if state["ai"]["transcription"]["mode"] == "api":
        onboarding.update_onboarding(data, LOCAL_TRANSCRIPTION)
    if keep_subscription:
        onboarding.disconnect_writer(data, GEMINI_AI)
        return
    if state["authoring_consent"] or state["ai"]["authoring"]["provider"] != "extractive":
        onboarding.set_authoring_consent(data, "extractive")


def _delete_and_confirm(store):
    store.delete()
    if store.read() is not None:
        raise OSError("Credential was not removed.")


def migrate_legacy_key(data, *, first_admin: str | None = None):
    legacy = secret_store.default_store()
    if legacy is None or (key := legacy.read()) is None:
        return
    if first_admin is None:
        target = secret_store.old_store()
        value = key
    else:
        if not desktop_ai.KEY_RE.fullmatch(key):
            raise OSError("Invalid legacy credential.")
        target = secret_store.account_store(first_admin)
        state = onboarding.load_onboarding(data)
        value = desktop_ai.GeminiKey(
            key, state["ai"]["transcription"]["mode"] == "api", GEMINI_AI in onboarding.connected_writers(state),
        ).account_value()
    if target is None:
        raise OSError("Credential storage unavailable.")
    existing = target.read()
    if existing is None:
        target.write(value)
        try:
            if target.read() != value:
                raise OSError("Could not confirm the copied credential.")
        except (OSError, UnicodeError):
            if legacy.read() == key:
                _delete_and_confirm(target)
            raise
    elif existing != value:
        raise OSError("Credential destination is occupied.")
    use_local_choices(data, keep_subscription=True)
    if legacy.read() != key:
        raise OSError("Legacy credential changed.")
    _delete_and_confirm(legacy)


def transcription_key(app, account_id=None):
    if not app.desktop:
        return None
    if app.account_keys is not None:
        current = transcription_credential(app, account_id)
        return current.key if current else None
    try:
        mode = onboarding.load_onboarding(app.args.data)["ai"]["transcription"]["mode"]
    except onboarding.OnboardingCorruptError:
        return None
    return app.keys.read() if mode == "api" and app.keys.supported else None


def transcription_credential(app, account_id):
    current = gemini_key(app, account_id)
    return current if current and current.voice else None


def gemini_key(app, account_id):
    keys = getattr(app, "account_keys", None)
    if keys is None or not account_id:
        return None
    role = app.account_role(account_id)
    if role not in ("member", "guest"):
        return None
    try:
        if role == "guest":
            if keys.has_saved_key(account_id):
                return None
        elif own := keys.read(account_id):
            return own if app.account_role(account_id) == role else None
        state = _onboarding_state(app)
        if state is None or not (key := app.keys.read()):
            return None
        setting = host_settings(app.args.data / "recordings")
        if setting is None:
            return None
        default, items = setting
        writes = GEMINI_AI in onboarding.connected_writers(state) and items.get("gemini", {}).get("on", True)
        if role == "guest":
            consent = onboarding.consented_writer(state)
            if not writes or (default or (consent or {}).get("provider")) != GEMINI_AI:
                return None
        voice = state["ai"]["transcription"]["mode"] == "api"
        if app.account_role(account_id) != role:
            return None
        return desktop_ai.GeminiKey(key, voice, writes, "shared")
    except OSError:
        return None


def _onboarding_state(app):
    if not app.desktop or app.shared_pc:
        return None
    try:
        return onboarding.load_onboarding(app.args.data)
    except onboarding.OnboardingCorruptError:
        return None


def authoring_writer(app, provider=None, account_id=None, **tools):
    if account_id and getattr(app, "account_keys", None) is not None and app.account_role(account_id) == "blocked":
        return None
    state = _onboarding_state(app)
    default = onboarding.consented_writer(state) if state is not None else None
    if provider is None:
        provider = default["provider"] if default else None
    isolated_gemini = provider == GEMINI_AI and getattr(app, "account_keys", None) is not None
    personal = gemini_key(app, account_id) if isolated_gemini else None
    if isolated_gemini:
        if personal is None or not personal.writes:
            return None
    elif state is None or provider not in onboarding.connected_writers(state):
        return None
    auto = bool(default and default["provider"] == provider and default["auto"])
    def bound(**fields):
        engine = catalog.PROVIDERS[provider].id
        def still_allowed():
            if isolated_gemini:
                current = gemini_key(app, account_id)
                return bool(current and current.writes and current.source == personal.source
                            and current.key == personal.key)
            return authoring_writer(app, provider, account_id) is not None

        permit = send.permit(engine, still_allowed)
        write = engines.writer(engine, **fields)
        return desktop_authoring.Writer(provider, auto, send.Bound(permit, write, fields.get("model", "")),
                                       personal.source if isolated_gemini else "")

    if provider in desktop_cli.CONNECTORS:
        return bound(env=app.tool_env, **tools)
    if provider == LOCAL_AI:
        saved = solo_wiki.load(app.args.data).get("local_ai") or {}
        url, name = str(saved.get("url") or ""), str(saved.get("model") or "")
        try:
            local_llm.LocalModel(url, name)
        except local_llm.LocalAIError:
            return None
        return bound(url=url, model=name)
    if isolated_gemini:
        return bound(key=personal.key)
    if provider != GEMINI_AI or not app.keys.supported:
        return None
    key = app.keys.read()
    if not key:
        return None
    return bound(key=key)


def _host_ai(app, writer, account_id):
    def complete(system, material, stop, **tools):
        current = writer if writer.key_source else authoring_writer(app, writer.provider, account_id, **tools)
        if current is None:
            raise desktop_authoring.AuthoringError("turned_off")
        try:
            return current.write(system, material, stop)
        finally:
            complete.used_model = getattr(current.write, "used_model", "")

    engine = catalog.PROVIDERS[writer.provider]
    suffix = {"own": "내 키", "shared": "공용 키"}.get(writer.key_source)
    name = f"{engine.name} ({suffix})" if suffix else engine.name
    return HostAI(engine.id, name, frozenset({engine.place.id} if engine.place else ()), complete,
                  own=writer.key_source == "own", key_source=writer.key_source)


def authoring_ai(app, account_id=None) -> tuple[str, dict[str, HostAI]]:
    signed_in = getattr(app, "account_keys", None) is not None
    if signed_in and app.account_role(account_id) == "blocked":
        return "", {}
    state = _onboarding_state(app)
    ais = {}
    default = ""
    consent = onboarding.consented_writer(state) if state is not None else None
    providers = list(onboarding.connected_writers(state)) if state is not None else []
    if signed_in and GEMINI_AI not in providers:
        providers.append(GEMINI_AI)
    for provider in providers:
        writer = authoring_writer(app, provider, account_id)
        if writer is None:
            continue
        ai = _host_ai(app, writer, account_id)
        ais[ai.id] = ai
        if consent and consent["provider"] == provider and not ai.own:
            default = ai.id
    return default, ais


class SetupApiMixin:
    def onboarding_corrupt(self, exc):
        recoverable = not onboarding.onboarding_path(self.app.args.data).is_symlink()
        error = public_error(exc)
        if recoverable:
            error += " 설정을 새로 시작하면 기존 파일은 백업으로 보관됩니다."
        return self._write_json(409, {"ok": False, "error": error, "recoverable": recoverable,
                                      "has_meetings": self.has_meetings()})

    def setup_body(self, csrf, *, verified_origin=False):
        if not hmac.compare_digest(self.headers.get("X-CSRF-Token", "").encode("utf-8"), csrf.encode("ascii")):
            self._discard_unread_body()
            return self._err(403, "화면을 새로 열고 다시 시도하세요.")
        size = self.headers.get("Content-Length", "")
        if ((not verified_origin and self.headers.get("Origin") != self.app.origin)
                or not re.fullmatch(r"[0-9]{1,5}", size)
                or int(size) > 16384
                or self.headers.get_content_type() != "application/json"):
            return self._err(400, "첫 설정 요청 형식을 확인하세요.")
        raw_body = self.rfile.read(int(size))
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._err(400, "첫 설정 요청 본문(JSON)을 해석할 수 없습니다.")
        if not isinstance(payload, dict):
            return self._err(400, "첫 설정 요청 본문은 JSON 객체여야 합니다.")
        return payload

    def has_meetings(self):
        manager = self.app.backend.session_manager
        return bool(manager.list_sessions(include_chunk_index=False) or manager.list_trash())

    def onboarding_answer(self, state, **extra):
        stored = bool(self.app.keys.read())
        state["ai"]["transcription"]["key_stored"] = stored
        sends_audio = state["ai"]["transcription"]["mode"] == "api" and self.app.keys.supported
        writer = authoring_writer(self.app)
        consent = onboarding.consented_writer(state)
        sends_text = writer.provider if writer and writer.provider != LOCAL_AI else ""
        if self.app.account_keys is not None and stored and (consent or {}).get("provider") == GEMINI_AI:
            sends_text = GEMINI_AI
        meetings = self.has_meetings()
        storage = {"dir": str(self.app.args.data), "free_bytes": shutil.disk_usage(self.app.args.data).free,
                   "can_change": (not meetings and self.account_store is None
                                  and not (self.app.devices and self.app.devices.has_paired()))}
        db_status = self.app.databases.status()
        return self._write_json(200, {"ok": True, "onboarding": state, "user_id": self.app.user,
                                      "has_meetings": meetings, "storage": storage,
                                      "sends_audio": sends_audio,
                                      "sends_text": sends_text,
                                      "local_ai": solo_wiki.load(self.app.args.data).get("local_ai"),
                                      "db_connected": bool(db_status["stored"]),
                                      "db_send_to": db_status["send_to"], **extra})

    def onboarding_api(self, csrf):
        if self.command == "GET":
            try:
                with self.app.onboarding_lock:
                    state = onboarding.load_onboarding(self.app.args.data)
            except onboarding.OnboardingCorruptError as exc:
                return self.onboarding_corrupt(exc)
            return self.onboarding_answer(state)
        if self.command != "POST":
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        payload = self.setup_body(csrf)
        if payload is None:
            return
        if payload == {"reset_corrupt": True}:
            try:
                with self.app.onboarding_lock:
                    result = onboarding.reset_corrupt_onboarding(self.app.args.data, self.app.databases.delete)
                    onboarding.sync_host_org_env("", fallback=self.app.inherited_org)
            except ValueError as exc:
                return self._err(400, public_error(exc))
            except OSError:
                return self._err(500, ONBOARDING_SAVE_FAILED)
            return self.onboarding_answer(result["onboarding"], backup_name=result["backup_name"])
        ai = payload.get("ai")
        stages = [value for value in ai.values() if isinstance(value, dict)] if isinstance(ai, dict) else []
        if any("key_stored" in value for value in stages):
            return self._err(400, "key_stored 값은 서버가 정합니다.")
        transcription = ai.get("transcription") if isinstance(ai, dict) else None
        if isinstance(transcription, dict) and transcription.get("mode") == "api" and not self.app.keys.read():
            return self._err(400, self.app.keys.reason or "API 키를 먼저 저장하세요.")
        try:
            with self.app.onboarding_lock:
                state = onboarding.update_onboarding(self.app.args.data, payload)
                onboarding.sync_host_org_env(state["org_name"], fallback=self.app.inherited_org)
        except onboarding.OnboardingCorruptError as exc:
            return self.onboarding_corrupt(exc)
        except ValueError as exc:
            return self._err(400, public_error(exc))
        except OSError:
            return self._err(500, ONBOARDING_SAVE_FAILED)
        return self.onboarding_answer(state)

    def authoring_api(self, csrf):
        if self.command not in ("POST", "PATCH"):
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        payload = self.setup_body(csrf)
        if payload is None:
            return
        provider, auto = payload.get("provider"), payload.get("auto", False)
        if provider not in ("extractive", *catalog.PROVIDERS) or not isinstance(auto, bool):
            return self._err(400, "지원하지 않는 작성 방식입니다.")
        change_only = self.command == "PATCH"
        if payload.get("disconnect") is True:
            try:
                with self.app.onboarding_lock:
                    state = onboarding.disconnect_writer(self.app.args.data, provider)
                if not onboarding.connected_writers(state):
                    self.app.databases.delete()
            except onboarding.OnboardingCorruptError as exc:
                return self.onboarding_corrupt(exc)
            except OSError:
                return self._err(500, ONBOARDING_SAVE_FAILED)
            return self.onboarding_answer(state)
        enabling = not change_only or auto
        if enabling and provider in desktop_cli.CONNECTORS:
            if self.app.shared_pc:
                return self._err(400, "공용 PC에서는 구독 도구를 쓰지 않습니다.")
            if payload.get("consent") is not True:
                return self._err(400, "계정 사용과 외부 전송에 동의해야 켤 수 있습니다.")
            reason = desktop_cli.unusable_reason(provider, self.app.tool_env)
            if reason:
                name = desktop_cli.CONNECTORS[provider].name
                return self._err(400, f"{name}를 켤 수 없습니다: {reason}")
        if enabling and provider == GEMINI_AI:
            if payload.get("consent") is not True:
                return self._err(400, "Google로 보내는 것에 동의해야 켤 수 있습니다.")
            if not self.app.keys.read():
                return self._err(400, self.app.keys.reason or "API 키를 먼저 저장하세요.")
        if enabling and provider == LOCAL_AI:
            if self.app.shared_pc:
                return self._err(400, "공용 PC에서는 로컬 AI 연결을 저장하지 않습니다.")
            url, name = payload.get("url"), payload.get("model")
            if not isinstance(url, str) or not isinstance(name, str) or len(url) > 200 or len(name) > 200:
                return self._err(400, "로컬 AI 주소와 모델 이름을 적어 주세요.")
            url, name = url.strip(), name.strip()
            try:
                local_llm.LocalModel(url, name).check()
            except local_llm.LocalAIError as exc:
                return self._err(400, exc.message_keeping("이전 설정"))
            solo_wiki.update(self.app.args.data, local_ai={"url": url, "model": name})
        try:
            with self.app.onboarding_lock:
                if change_only:
                    consent = onboarding.consented_writer(onboarding.load_onboarding(self.app.args.data))
                    if not consent or consent["provider"] != provider:
                        return self._err(400, "작성 AI가 바뀌었습니다. 첫 설정을 다시 열어 확인하세요.")
                state = onboarding.set_authoring_consent(self.app.args.data, provider, auto)
                if not change_only:
                    clear_default(self.app.args.data / "recordings")
            if provider == "extractive":
                self.app.databases.delete()
        except onboarding.OnboardingCorruptError as exc:
            return self.onboarding_corrupt(exc)
        except OSError:
            return self._err(500, ONBOARDING_SAVE_FAILED)
        return self.onboarding_answer(state)

    def _legacy_stores(self):
        legacy = secret_store.default_store()
        if legacy is None:
            raise OSError("Credential storage unavailable.")
        old = secret_store.old_store()
        return (legacy, old) if old is not None else (legacy,)

    def _keys_status(self):
        status = self.app.keys.status()
        if self.app.account_keys is not None:
            status["legacy_stored"] = self.app.keys.supported and any(
                store.read() is not None for store in self._legacy_stores())
        return status

    def ai_keys_api(self, csrf):
        if self.command not in ("GET", "POST", "DELETE"):
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        try:
            if self.command == "GET":
                return self._write_json(200, {"ok": True, **self._keys_status()})
            if self.app.account_keys is not None and not self.app.keys.supported:
                self._discard_unread_body()
                return self._err(403, self.app.keys.reason)
            payload = self.setup_body(csrf)
            if payload is None:
                return
            if payload.get("provider") != GEMINI_AI:
                return self._err(400, "지원하지 않는 API입니다.")
            if self.command == "POST":
                if payload.get("migrate_legacy") is True:
                    return self._err(400, "이전 키는 공용 키로 옮길 수 없습니다. 함께 쓸 키를 직접 등록하세요.")

                def before_write():
                    if self.app.account_keys is not None and not self.app.keys.read():
                        use_local_choices(self.app.args.data, keep_subscription=True)

                with self.app.onboarding_lock:
                    self.app.keys.save(payload.get("key"), before_write=before_write)
            else:
                if payload.get("remove_legacy") is True:
                    if self.app.account_keys is None:
                        return self._err(400, "로그인을 켠 뒤 이전 키를 지울 수 있습니다.")
                    with self.app.onboarding_lock:
                        for store in self._legacy_stores():
                            _delete_and_confirm(store)
                    return self._write_json(200, {"ok": True, **self._keys_status()})
                with self.app.onboarding_lock:
                    use_local_choices(self.app.args.data, keep_subscription=True)
                    if self.app.account_keys is None and not onboarding.connected_writers(
                            onboarding.load_onboarding(self.app.args.data)):
                        self.app.databases.delete()
                    self.app.keys.delete()
            return self._write_json(200, {"ok": True, **self._keys_status()})
        except desktop_ai.KeyRefused as exc:
            return self._err(400, public_error(exc))
        except onboarding.OnboardingCorruptError as exc:
            return self.onboarding_corrupt(exc)
        except (OSError, UnicodeError):
            return self._err(500, "API 키 저장소를 쓰지 못했습니다. Windows 계정의 자격 증명 관리자를 확인하세요.")

    def my_key_api(self, account_id, csrf):
        if self.command not in ("GET", "POST", "DELETE"):
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        keys = self.app.account_keys
        try:
            if self.command != "GET":
                payload = self.setup_body(csrf, verified_origin=True)
                if payload is None:
                    return
                if payload.get("provider", GEMINI_AI) != GEMINI_AI or any(
                    name in payload and not isinstance(payload[name], bool) for name in ("voice", "writes")
                ) or ("key" in payload and not isinstance(payload["key"], str)):
                    return self._err(400, "API 키 요청 형식을 확인하세요.")
                if self.command == "POST":
                    keys.save(account_id, payload.get("key"), voice=payload.get("voice"), writes=payload.get("writes"))
                else:
                    keys.delete(account_id)
            return self._write_json(200, {"ok": True, **keys.status(account_id)})
        except desktop_ai.KeyRefused as exc:
            return self._err(400, public_error(exc))
        except OSError:
            return self._err(500, "API 키 저장소에 접근하지 못했습니다.")

    def wiki_folder_api(self, csrf):
        if self.command not in ("GET", "POST", "DELETE"):
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        data = self.app.args.data
        try:
            if self.command != "GET":
                payload = self.setup_body(csrf)
                if payload is None:
                    return
                folder = ""
                if self.command == "POST":
                    folder = payload.get("dir")
                    if not isinstance(folder, str):
                        return self._err(400, "위키 폴더 경로를 적어 주세요.")
                    folder = folder.strip()
                    problem = solo_wiki.folder_problem(data, folder)
                    if problem:
                        return self._err(400, problem)
                with self.app.onboarding_lock:
                    solo_wiki.update(data, wiki_dir=folder)
        except OSError:
            return self._err(500, ONBOARDING_SAVE_FAILED)
        folder = str(solo_wiki.load(data).get("wiki_dir") or "")
        reply = {"ok": True, "dir": folder}
        if folder:
            try:
                reply["connected"] = not solo_wiki.folder_problem(data, folder)
            except (OSError, ValueError, RuntimeError):
                reply["connected"] = False
        return self._write_json(200, reply)

    def source_folder_api(self, csrf):
        if self.command not in ("GET", "POST", "DELETE"):
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        from realminute_connect.convert import Refused

        index = self.app.search_index
        if index is None:
            reason = ("공용 PC에서는 자료 폴더를 연결하지 않습니다." if self.app.shared_pc
                      else "로그인 계정을 쓰는 동안에는 자료 폴더를 연결할 수 없습니다.")
            if self.command != "GET":
                self._discard_unread_body()
                return self._err(409, reason)
            return self._write_json(200, {"ok": True, "supported": False, "reason": reason})
        try:
            if self.command == "DELETE":
                if self.setup_body(csrf) is None:
                    return
                index.disconnect()
            elif self.command == "POST":
                payload = self.setup_body(csrf)
                if payload is None:
                    return
                if "model" in payload:
                    model = payload["model"]
                    if not isinstance(model, str):
                        return self._err(400, "모델 파일 경로를 확인하세요.")
                    try:
                        index.import_model(model)
                    except (Refused, source_model.Refused, OSError) as exc:
                        return self._err(400, public_error(exc))
                    return self._write_json(200, {"ok": True, "supported": True, **index.status()})
                folder, semantic = payload.get("dir"), payload.get("semantic", True)
                if not isinstance(semantic, bool) or not (folder is None or isinstance(folder, str)):
                    return self._err(400, "자료 폴더 설정 형식을 확인하세요.")
                if folder is None:
                    index.set_semantic(semantic)
                else:
                    path = Path(folder.strip())
                    if not path.is_absolute() or not path.is_dir():
                        return self._err(400, "폴더를 열 수 없습니다. 폴더의 전체 경로를 확인하세요.")
                    try:
                        index.connect(path, semantic=semantic)
                    except Refused as exc:
                        return self._err(400, public_error(exc))
        except OSError:
            return self._err(500, "자료 폴더 설정을 저장하지 못했습니다. 저장 폴더의 권한과 남은 용량을 확인하세요.")
        return self._write_json(200, {"ok": True, "supported": True, **index.status()})

    def database_api(self, csrf, *, testing=False):
        if testing:
            if self.command != "POST":
                return self._err(405, "지원하지 않는 요청 방식입니다.")
        elif self.command not in ("GET", "POST", "DELETE"):
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        try:
            if not testing and self.command == "GET":
                return self._write_json(200, {"ok": True, **self.app.databases.status()})
            payload = self.setup_body(csrf)
            if payload is None:
                return
            if testing:
                connection = desktop_database.parse_connection(payload) if payload else None
                self.app.databases.test(connection)
                return self._write_json(200, {"ok": True, "read_only": True})
            if self.command == "DELETE":
                self.app.databases.delete()
                return self._write_json(200, {"ok": True, **self.app.databases.status()})
            if payload.get("consent") is not True:
                return self._err(400, "문서 발췌를 AI 제공자로 보내는 것에 동의해야 저장할 수 있습니다.")
            try:
                with self.app.onboarding_lock:
                    consent = onboarding.consented_writer(onboarding.load_onboarding(self.app.args.data))
            except onboarding.OnboardingCorruptError as exc:
                return self.onboarding_corrupt(exc)
            if self.app.account_keys is not None:
                account_id = self._requester_id()
                selected = payload.get("reconfirm", payload.get("remember_send", payload.get("provider")))
                if selected is None and consent is not None:
                    selected = consent["provider"]
                recordings = self.app.backend.session_manager.base_dir
                if not isinstance(selected, str) or writer_for(recordings, selected, account_id) is None:
                    return self._err(400, "이 계정에서 사용할 작성 AI를 먼저 켜세요.")
                consent = {"provider": selected}
            if not consent:
                return self._err(400, "AI 작성을 먼저 켜야 데이터베이스를 연결할 수 있습니다.")
            if consent["provider"] == LOCAL_AI:
                return self._err(400, "로컬 AI 작성에는 아직 데이터베이스를 참고하지 않습니다.")
            if "reconfirm" in payload:
                if payload["reconfirm"] != consent["provider"]:
                    return self._err(400, "작성 AI가 바뀌었습니다. 첫 설정을 다시 열어 확인하세요.")
                self.app.databases.allow(consent["provider"])
                return self._write_json(200, {"ok": True, **self.app.databases.status()})
            if payload.get("provider", consent["provider"]) != consent["provider"]:
                return self._err(400, "작성 AI가 바뀌었습니다. 첫 설정을 다시 열어 확인하세요.")
            if "remember_send" in payload:
                if payload["remember_send"] != consent["provider"]:
                    return self._err(400, "작성 AI가 바뀌었습니다. 첫 설정을 다시 열어 확인하세요.")
                self.app.databases.stop_asking_for(consent["provider"], payload.get("excerpts_for"))
                return self._write_json(200, {"ok": True, **self.app.databases.status()})
            connection = desktop_database.parse_connection(
                {**payload, "send_to": consent["provider"], "remember": ""}, require_send_to=True,
            )
            self.app.databases.save(connection)
            return self._write_json(200, {"ok": True, **self.app.databases.status()})
        except desktop_database.DatabaseRefused as exc:
            return self._err(400, public_error(exc))
        except OSError:
            return self._err(500, "데이터베이스 연결 저장소를 쓰지 못했습니다. Windows 계정의 자격 증명 관리자를 확인하세요.")

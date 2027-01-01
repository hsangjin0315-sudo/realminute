from __future__ import annotations

import os
import sys
from pathlib import Path

from . import authoring_choices, press, text_authoring
from .recording import RecordingServer
from .speech_languages import normalize_meeting_language

_TRANSCRIBE = ("import pathlib, sys; sys.path.insert(0, {source!r}); "
               "from realminute import media_process; media_process.restrict_to(pathlib.Path({data!r})); "
               "from realminute.transcribe import main; sys.exit(main())")


class SoloServer(RecordingServer):
    always_needs_press = True
    pretranscribes = False
    reads_local_receipts = True

    def __init__(self, root: Path, model, *, data: Path, api_key=lambda account_id=None: None, ai=lambda account_id=None: ("", {}),
                 reference=lambda query, provider, cancel: ("", ""), excerpts_token=lambda provider: "",
                 account_role=lambda account_id: "solo", isolated_keys=False, voice_credential=None):
        self.model = model
        self.data = Path(data).resolve()
        self.api_key = api_key
        self.isolated_keys = isolated_keys
        self.voice_credential = voice_credential

        def inputs(session, should_cancel, choice):
            query = (session.project or "").strip() or (session.title or "").strip()
            excerpts, ref_note = "", ""
            if choice.places and query:
                granted = {"confirmed": session.excerpts_yes_for} if session.excerpts_yes_for else {}
                excerpts, ref_note = reference(query, choice.id, should_cancel, **granted)
            attachments, notices = text_authoring.attachments(session)
            return {"reference": excerpts, "attachments": attachments, "note": " ".join([*notices, ref_note]).strip()}

        authoring_choices.set_host(root, authoring_choices.Host(
            connected=ai, voice=lambda account_id=None: frozenset({press.VOICE}) if api_key(account_id) else frozenset(),
            inputs=inputs,
            excerpts_token=excerpts_token, account_role=account_role, voice_key_source=self.voice_key_source))
        super().__init__("127.0.0.1", 0, Path(root), authoring_runner=object(), bind=False)

    def transcribe_command(self):
        source = str(Path(__file__).resolve().parents[1])
        return [sys.executable, "-I", "-B", "-X", "utf8", "-c",
                _TRANSCRIBE.format(source=source, data=str(self.data))]

    def voice_key_source(self, account_id):
        current = self.voice_credential(account_id) if self.voice_credential else None
        return current.source if current else ""

    def transcribe_env(self, account_id=None):
        return self.transcribe_launch(account_id)[0]

    def transcribe_launch(self, account_id):
        temporary = {name: str(self.data) for name in ("TMPDIR", "TEMP", "TMP")}
        if self.isolated_keys and self.voice_credential:
            current = self.voice_credential(account_id)
            key = current.key if current else ""
            return {**temporary, "GEMINI_API_KEY": key, "GOOGLE_API_KEY": key}, current.source if current else ""
        key = self.api_key(account_id)
        if self.isolated_keys:
            return {**temporary, "GEMINI_API_KEY": key or "", "GOOGLE_API_KEY": key or ""}, "own" if key else ""
        return {**temporary, **({"GEMINI_API_KEY": key, "GOOGLE_API_KEY": key} if key else {})}, ""

    def engine_args(self, language, account_id=None):
        if self.api_key(account_id):
            return super().engine_args(language, account_id)
        return ["--engine", "whisper", "--model", str(self.model),
                "--languages", normalize_meeting_language(language).replace("-", ",")]

    def engine_for(self, language, account_id=None):
        return super().engine_for(language, account_id) if self.api_key(account_id) else "whisper"

    def _open_owned_captions(self):
        pass

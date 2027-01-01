from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from copy import copy
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock

from .. import meeting_info, prior_minutes
from ..failure_cause import safe_to_show
from ..model_guard import is_session_file
from ..fileio import atomic_write_bytes, atomic_write_text, read_session_bytes
from ..job import _artifact_json, _artifact_minutes_index, _index_with_record, _review_source_files, next_minutes_version, sha256_text
from ..minutes_artifacts import MinutesArtifacts, artifact_text
from .inputs import _completed_memo_only_replacement
from .rebuild import project_identity, stored_info_tokens, usable_transcript_id
from .session import _SessionLock


class McpAuthoringAttempt:
    @staticmethod
    def workspace_root(recordings_dir: Path) -> Path:
        return recordings_dir.resolve() / ".mcp-attempts"

    @staticmethod
    def workspace_is_private(root):
        try:
            info = root.lstat()
        except OSError:
            return False
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == getattr(os, "getuid", lambda: -1)()
                and not info.st_mode & 0o077)

    @staticmethod
    def workspace_prefix(session) -> str:
        key = hashlib.sha256(session.session_id.encode()).hexdigest()[:20]
        return f"attempt-{key}-"

    def __init__(self, session, project, reference, workspace_root, *, select_prior=False):
        self.session = session
        self.project = project
        self.binding = self._binding()
        workspace_root.mkdir(mode=0o700, exist_ok=True)
        if not self.workspace_is_private(workspace_root):
            raise PermissionError("MCP workspace is not private")
        root = Path(mkdtemp(prefix=self.workspace_prefix(session), dir=workspace_root))
        (root / "minutes").mkdir()
        with MinutesArtifacts(root) as artifacts:
            name = root.name + self._workspace_id(artifacts)
        self.root = root.rename(root.with_name(name))
        self.prior = prior_minutes.Selection(session, self.root) if select_prior else None
        try:
            self._capture(reference)
        except BaseException:
            self.close()
            raise

    def _binding(self):
        return (
            self.session.note_revision,
            stored_info_tokens(self.session),
            next_minutes_version(self.session.session_dir / "minutes"),
            usable_transcript_id(self.session),
            self._input_digests(),
        )

    def _authoring_files(self):
        live = self.session
        sources = [live.bundle_path, live.notes_path, live.session_dir / "transcription_bundle.json",
                   live.memo_raw_path, live.memo_blocks_path, live.speaker_mapping_path,
                   live.participants_raw_path, live.extra_paths_path]
        sources.extend(live.session_dir / item for item in live.list_attachments())
        root = live.session_dir.resolve()
        for source in sources:
            relative = source.relative_to(live.session_dir)
            if source.is_file() and source.resolve() == root / relative and is_session_file(source, root):
                yield source, relative

    def _input_digests(self):
        digests = {}
        for source, relative in self._authoring_files():
            with source.open("rb") as stream:
                digests[relative] = hashlib.file_digest(stream, "sha256").digest()
        return digests

    def matches(self):
        try:
            if (self.session._retired or project_identity(self.session) != self.project
                    or self._binding() != self.binding):
                return False
            if self.reference is None:
                return True
            with MinutesArtifacts(self.root) as artifacts:
                data = artifacts.read((), self.reference.name, limit=self.reference_size + 1)
                return hashlib.sha256(data).digest() == self.reference_digest
        except OSError:
            return False

    def _capture(self, reference):
        live = self.session
        shadow = copy(live)
        for name, value in vars(live).items():
            if isinstance(value, Path) and value.is_relative_to(live.session_dir):
                setattr(shadow, name, self.root / value.relative_to(live.session_dir))
        shadow._lock = _SessionLock()
        shadow._save_lock = Lock()
        shadow._announce = lambda: None
        shadow.info_changes = list(live.info_changes)
        self.shadow = shadow

        for source, relative in self._authoring_files():
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(read_session_bytes(source))
        baseline = self.binding[2] - 1
        if baseline:
            (self.root / "minutes" / f"v{baseline}").mkdir(parents=True)
        self.reference = None
        if reference:
            self.reference = self.root / "search-reference.md"
            encoded = reference.encode("utf-8")
            self.reference_size = len(encoded)
            self.reference_digest = hashlib.sha256(encoded).digest()
            atomic_write_text(self.reference, reference)
        shadow._save_metadata()

    @staticmethod
    def _workspace_id(artifacts):
        return f"-{artifacts.directory_id(())}-{artifacts.directory_id(('minutes',))}"

    @classmethod
    def owns_workspace(cls, root):
        try:
            with MinutesArtifacts(root) as artifacts:
                return root.name.endswith(cls._workspace_id(artifacts))
        except OSError:
            return False

    @classmethod
    def discard_workspace(cls, root):
        if not cls.workspace_is_private(root.parent) or not cls.workspace_is_private(root):
            return
        with MinutesArtifacts(root) as artifacts:
            if not root.name.endswith(cls._workspace_id(artifacts)):
                return
            for parts in (("minutes",), ()):
                folder = artifacts.directory(parts)
                for name in artifacts.names(parts):
                    if not parts and name == "minutes":
                        continue
                    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        shutil.rmtree(name, dir_fd=folder)
                    else:
                        os.unlink(name, dir_fd=folder)
            os.rmdir("minutes", dir_fd=artifacts.directory(()))
        root.rmdir()

    def close(self):
        self.discard_workspace(self.root)

    def copy_review_source(self, version, record, source_sha):
        folder = self.session.session_dir
        paths, _, error = _review_source_files(folder, version, record)
        if error:
            raise safe_to_show(ValueError(error))
        destination = self.root / "minutes" / f"v{version}"
        destination.mkdir(exist_ok=True)
        for path in paths:
            data = read_session_bytes(path, session_root=folder)
            if path.name == "minutes.md" and hashlib.sha256(data).hexdigest() != source_sha:
                raise safe_to_show(ValueError("검토 대상 판본이 바뀌었습니다. 다시 확인하세요."))
            atomic_write_bytes(destination / path.name, data, refuse_symlink=True)
        atomic_write_bytes(destination.parent / "index.json",
                           read_session_bytes(folder / "minutes" / "index.json", session_root=folder))

    def resume_version(self, prior):
        version = prior.get("minutes_version")
        if not version or version not in (prior.get("minutes_versions") or []):
            return None
        with MinutesArtifacts(self.root) as staged:
            data = staged.read(("minutes", f"v{version}"), "minutes.md")
            if sha256_text(artifact_text(data)) != prior.get("minutes_sha256"):
                raise safe_to_show(ValueError("이전 작성 판본이 바뀌었습니다. 다시 작성하세요."))
        return version

    @contextmanager
    def publication(self, result, binding):
        created = []
        target = MinutesArtifacts(self.session.session_dir)
        try:
            with target, MinutesArtifacts(self.root) as staged:
                if not target.owns_minutes(binding):
                    raise OSError("minutes directory changed")
                if not self.root.name.endswith(self._workspace_id(staged)):
                    raise OSError("authoring workspace changed")
                self._prepare_publication(target, result, created, staged)
                yield target
        finally:
            if not target.committed:
                for path in reversed(created):
                    try:
                        path.rmdir()
                    except OSError:
                        pass

    def _prepare_publication(self, target, result, created, staged=None):
        if not result.get("minutes_versions"):
            return
        minutes = target.directory(("minutes",))
        index = _artifact_minutes_index(target)
        current = index["current_version"]
        with nullcontext(staged) if staged is not None else MinutesArtifacts(self.root) as staged:
            for version in result.get("minutes_versions") or []:
                parts = ("minutes", f"v{version}")
                if version < self.binding[2] or any(r["version"] == version for r in index["versions"]):
                    raise ValueError("minutes version already exists")
                record = json.loads(staged.read(parts, "meta.json"))
                prior = getattr(self, "prior", None)
                if prior is not None:
                    record.setdefault("trace", {})["prior_minutes_sources"] = sorted(prior.sources)
                record["path"] = str(self.session.session_dir.joinpath(*parts, "minutes.md"))
                inputs = record.get("trace", {}).get("inputs", {})
                for key in ("bundle", "memo_raw", "extra_paths"):
                    if isinstance(inputs.get(key), str):
                        inputs[key] = inputs[key].replace(str(self.root), str(self.session.session_dir), 1)
                os.mkdir(parts[-1], dir_fd=minutes)
                created.append(self.session.session_dir.joinpath(*parts))
                for file in record["files"]:
                    name = file["name"]
                    target.write(parts, name, staged.read(parts, name), create_only=True)
                for name in ("meeting_purpose.txt", "info_update.json", "review_changes.json", "share_brief.txt", "share_brief.json"):
                    data = staged.read(parts, name, optional=True)
                    if data is not None:
                        target.write(parts, name, data, create_only=True)
                target.write(parts, "meta.json", _artifact_json(record), create_only=True)
                index = _index_with_record(index, version, record)
        index["current_version"] = result.get("minutes_version") or current
        target.write(("minutes",), "index.json", _artifact_json(index))

    @contextmanager
    def session_publication(self, result):
        live = self.session
        fields = (
            "title", "title_source", "project", "project_source", "project_id", "_meeting_date", "meeting_date_source",
            "meeting_time", "meeting_time_source", "venue", "agenda", "participants_status",
            "info_changes", "review_stage", "doc_profile", "pipeline_bundle_path", "canonical_raw_path",
            "canonical_wiki_path", "canonical_written", "pending_questions", "pending_questions_version", "last_report_text",
            "minutes_current_version", "memo_only_rebuilt_version",
            "referenced_meetings",
        )
        state = {name: getattr(live, name) for name in fields}
        files = {path: read_session_bytes(path) if path.exists() else None
                 for path in (live.meta_path, live.participants_raw_path)}
        binding = self.binding
        try:
            self._apply_session(result)
            yield
        except BaseException:
            for name, value in state.items():
                setattr(live, name, value)
            for path, before in files.items():
                after = read_session_bytes(path) if path.exists() else None
                if after != before:
                    if before is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write_bytes(path, before, refuse_symlink=True, keep_mode=True)
            self.binding = binding
            raise

    def _apply_session(self, result):
        live, shadow = self.session, self.shadow
        known = {row["id"] for row in live.info_changes}
        changes = [row for row in shadow.info_changes if row["id"] not in known]
        meeting_info.apply_info(live, {row["field"]: row["after"] for row in changes}, source="ai")
        live.info_changes = (live.info_changes + changes)[-meeting_info.INFO_CHANGES_MAX:]
        live.review_stage = result["review_stage"]
        live.doc_profile = shadow.doc_profile
        live.pipeline_bundle_path = str(live.bundle_path)
        live.canonical_raw_path = shadow.canonical_raw_path
        live.canonical_wiki_path = shadow.canonical_wiki_path
        live.canonical_written = False
        live.pending_questions = result.get("questions") or []
        live.pending_questions_version = result.get("minutes_version") if live.pending_questions else None
        live.last_report_text = (result.get("report_text") or "")[:4000]
        if result.get("minutes_version"):
            live.minutes_current_version = result["minutes_version"]
            if not result.get("validation_errors") and not result.get("inputs_refused"):
                live.sync_inferred_title()
        prior = getattr(self, "prior", None)
        if prior is not None and (result.get("minutes_versions") or result.get("questions")):
            live.referenced_meetings = list(dict.fromkeys([*live.referenced_meetings, *sorted(prior.sources)]))
        if live.memo_only_rebuilt_version is None:
            live.memo_only_rebuilt_version = _completed_memo_only_replacement(live, result)
        live._save_metadata(notify=False)
        self.binding = self._binding()

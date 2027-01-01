"""Synthetic host artifact-boundary regressions; no subprocess or provider calls."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from realminute import authoring_choices
from realminute import job
from realminute import minutes_artifacts as boundary
from test_job import GOOD_MINUTES


def _session(tmp_path):
    session = tmp_path / "session"
    version = session / "minutes" / "v1"
    version.mkdir(parents=True)
    (version / "minutes.md").write_text(GOOD_MINUTES, encoding="utf-8")
    return session, version


def _outside(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("minutes.md", "v1-e.md", "meta.json", "index.json", "meeting_purpose.txt"):
        (outside / name).write_bytes(b"synthetic outside sentinel\r\n")
    return outside


def _snapshot(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _register(session, files, trace=None):
    return job.register_skill_outputs(session, files, {}, None, trace=trace)


@pytest.mark.parametrize("linked", ["minutes", "version", "main", "external", "loose", "target"])
def test_collection_rejects_links_without_moving_sources(tmp_path, linked):
    session, version = _session(tmp_path)
    minutes = version.parent
    loose = minutes / "v1-e.md"
    loose.write_bytes(b"synthetic external\r\n")
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    source_version, source_minutes = version, minutes
    if linked == "minutes":
        held = session / "held-minutes"
        minutes.rename(held)
        minutes.symlink_to(outside, target_is_directory=True)
        source_minutes, source_version = held, held / "v1"
    elif linked == "version":
        held = minutes / "held-version"
        version.rename(held)
        version.symlink_to(outside, target_is_directory=True)
        source_version = held
    else:
        paths = {"main": version / "minutes.md", "external": version / "extra.md",
                 "loose": loose, "target": version / "v1-e.md"}
        path = paths[linked]
        if path.exists():
            path.rename(path.with_name(path.name + ".held"))
        path.symlink_to(outside / ("minutes.md" if linked == "main" else "v1-e.md"))
    assert job.collect_minutes_outputs(session) == []
    assert _snapshot(outside) == before
    source = source_version / ("minutes.md.held" if linked == "main" else "minutes.md")
    assert source.read_text(encoding="utf-8") == GOOD_MINUTES
    source = source_minutes / ("v1-e.md.held" if linked == "loose" else "v1-e.md")
    assert source.read_bytes() == b"synthetic external\r\n"
    assert not (source_version / "meta.json").exists()
    assert not (source_minutes / "index.json").exists()
    if linked not in ("target",):
        assert not (source_version / "v1-e.md").exists()


@pytest.mark.parametrize("linked", ["minutes", "version", "main", "external", "meta", "index", "purpose"])
def test_registration_rechecks_links_and_preserves_prior_bytes(tmp_path, linked):
    session, version = _session(tmp_path)
    minutes = version.parent
    (version / "extra.md").write_bytes(b"synthetic external\n")
    (version / "meta.json").write_bytes(b"synthetic incomplete metadata\n")
    (minutes / "index.json").write_bytes(b'{"current_version":0,"versions":[]}\n')
    (version / "meeting_purpose.txt").write_bytes(b"auto progress\n")
    files = job.collect_minutes_outputs(session)
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    source_version, source_minutes = version, minutes
    if linked == "minutes":
        held = session / "held-minutes"
        minutes.rename(held)
        minutes.symlink_to(outside, target_is_directory=True)
        source_minutes, source_version = held, held / "v1"
    elif linked == "version":
        held = minutes / "held-version"
        version.rename(held)
        version.symlink_to(outside, target_is_directory=True)
        source_version = held
    else:
        paths = {"main": version / "minutes.md", "external": version / "extra.md",
                 "meta": version / "meta.json", "index": minutes / "index.json",
                 "purpose": version / "meeting_purpose.txt"}
        path = paths[linked]
        path.rename(path.with_name(path.name + ".held"))
        path.symlink_to(outside / ("v1-e.md" if linked == "external" else path.name))
    assert _register(session, files) == []
    assert _snapshot(outside) == before
    for name, kind, content in (
        ("minutes.md", "main", GOOD_MINUTES.encode()),
        ("extra.md", "external", b"synthetic external\n"),
        ("meta.json", "meta", b"synthetic incomplete metadata\n"),
    ):
        assert (source_version / (name + ".held" if linked == kind else name)).read_bytes() == content
    index_name = "index.json.held" if linked == "index" else "index.json"
    assert (source_minutes / index_name).read_bytes() == b'{"current_version":0,"versions":[]}\n'


def test_loose_collection_registration_reload_and_provenance(tmp_path):
    session, version = _session(tmp_path)
    loose = version.parent / "v1-e.md"
    loose.write_bytes(b"synthetic external\r\n")
    (version / "meeting_purpose.txt").write_bytes(b"manual progress\n")
    files = job.collect_minutes_outputs(session)
    assert {f["name"] for f in files} == {"minutes.md", "v1-e.md"}
    assert loose.read_bytes() == (version / "v1-e.md").read_bytes() == b"synthetic external\r\n"
    trace = {"skill_version": "synthetic-v1", "resumed_from_answer": True}
    records = _register(session, files, trace)
    assert len(records) == 1
    assert records[0]["stage"] == "review_pending"
    assert records[0]["trace"] == trace
    assert records[0]["meeting_purpose"] == "progress"
    assert records[0]["meeting_purpose_mode"] == "manual"
    assert len(records[0]["files"]) == 2
    meta = version / "meta.json"
    before, mtime = meta.read_bytes(), meta.stat().st_mtime_ns
    assert _register(session, job.collect_minutes_outputs(session), {"skill_version": "later"}) == records
    assert meta.read_bytes() == before and meta.stat().st_mtime_ns == mtime
    assert json.loads((version.parent / "index.json").read_bytes())["versions"] == records


def test_loose_collection_keeps_existing_version_output(tmp_path):
    session, version = _session(tmp_path)
    loose = version.parent / "v1-e.md"
    loose.write_bytes(b"synthetic loose revision\r\n")
    target = version / "v1-e.md"
    target.write_bytes(b"synthetic existing revision\r\n")
    files = job.collect_minutes_outputs(session)
    assert {f["name"] for f in files} == {"minutes.md", "v1-e.md"}
    assert loose.read_bytes() == b"synthetic loose revision\r\n"
    assert target.read_bytes() == b"synthetic existing revision\r\n"


@pytest.mark.parametrize("entry", ["collect", "register"])
def test_staging_failure_preserves_all_original_outputs(tmp_path, monkeypatch, entry):
    session, version = _session(tmp_path)
    loose = version.parent / "v1-e.md"
    loose.write_bytes(b"synthetic external\r\n")
    files = job.collect_minutes_outputs(session)
    if entry == "collect":
        (version / "v1-e.md").unlink()

    def fail_fsync(fd):
        raise OSError("synthetic staging failure")

    monkeypatch.setattr(boundary.os, "fsync", fail_fsync)
    result = job.collect_minutes_outputs(session) if entry == "collect" else _register(session, files)
    assert result == []
    assert loose.read_bytes() == b"synthetic external\r\n"
    assert (version / "minutes.md").read_text(encoding="utf-8") == GOOD_MINUTES
    assert not (version / "meta.json").exists()
    assert not (version.parent / "index.json").exists()
    assert not list(version.parent.rglob(".minutes-*.tmp"))


@pytest.mark.parametrize("replace_directory", ["minutes", "version"])
def test_collection_directory_swap_after_validation_fails_closed(tmp_path, monkeypatch, replace_directory):
    session, version = _session(tmp_path)
    minutes = version.parent
    loose = minutes / "v1-e.md"
    loose.write_bytes(b"synthetic external\r\n")
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    real_link = os.link
    swapped = []
    held = session / "held-minutes" if replace_directory == "minutes" else minutes / "held-version"

    def swap_then_link(src, dst, **kwargs):
        if dst == "v1-e.md" and not swapped:
            original = minutes if replace_directory == "minutes" else version
            original.rename(held)
            original.symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(boundary.os, "link", swap_then_link)
    assert job.collect_minutes_outputs(session) == []
    assert swapped == [True]
    assert _snapshot(outside) == before
    source_minutes = held if replace_directory == "minutes" else minutes
    source_version = held / "v1" if replace_directory == "minutes" else held
    assert (source_minutes / "v1-e.md").read_bytes() == b"synthetic external\r\n"
    assert (source_version / "minutes.md").read_text(encoding="utf-8") == GOOD_MINUTES
    assert not (source_version / "v1-e.md").exists()


@pytest.mark.parametrize("entry", ["collect", "register"])
def test_directory_swap_immediately_before_host_read_uses_pinned_fd(tmp_path, monkeypatch, entry):
    session, version = _session(tmp_path)
    files = job.collect_minutes_outputs(session)
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    held = version.parent / "held-version"
    real_open = os.open
    swapped = []

    def swap_then_open(name, flags, *args, **kwargs):
        if name == "minutes.md" and kwargs.get("dir_fd") is not None and not swapped:
            version.rename(held)
            version.symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(boundary.os, "open", swap_then_open)
    result = job.collect_minutes_outputs(session) if entry == "collect" else _register(session, files)
    assert result == [] and swapped == [True]
    assert _snapshot(outside) == before
    assert (held / "minutes.md").read_text(encoding="utf-8") == GOOD_MINUTES
    assert not (held / "meta.json").exists()
    assert not (version.parent / "index.json").exists()


@pytest.mark.parametrize("replace_directory", ["minutes", "version"])
@pytest.mark.parametrize("publication", ["meta.json", "index.json"])
def test_registration_directory_swap_before_publication_rolls_back(tmp_path, monkeypatch, replace_directory, publication):
    session, version = _session(tmp_path)
    minutes = version.parent
    old_meta = b"synthetic prior incomplete meta\n"
    old_index = b'{"current_version":0,"versions":[]}\n'
    (version / "meta.json").write_bytes(old_meta)
    (minutes / "index.json").write_bytes(old_index)
    files = job.collect_minutes_outputs(session)
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    real_replace = os.replace
    swapped = []
    held = session / "held-minutes" if replace_directory == "minutes" else minutes / "held-version"

    def swap_then_replace(src, dst, **kwargs):
        if dst == publication and not swapped:
            original = minutes if replace_directory == "minutes" else version
            original.rename(held)
            original.symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(boundary.os, "replace", swap_then_replace)
    assert _register(session, files) == []
    assert swapped == [True]
    assert _snapshot(outside) == before
    source_minutes = held if replace_directory == "minutes" else minutes
    source_version = held / "v1" if replace_directory == "minutes" else held
    assert (source_version / "meta.json").read_bytes() == old_meta
    assert (source_minutes / "index.json").read_bytes() == old_index
    assert (source_version / "minutes.md").read_text(encoding="utf-8") == GOOD_MINUTES


@pytest.mark.parametrize("after_publication", [False, True])
def test_index_failure_restores_metadata_then_retry_recovers(tmp_path, monkeypatch, after_publication):
    session, version = _session(tmp_path)
    minutes = version.parent
    old_meta = b"synthetic interrupted metadata\n"
    old_index = b'{"current_version":0,"versions":[]}\n'
    (version / "meta.json").write_bytes(old_meta)
    (minutes / "index.json").write_bytes(old_index)
    files = job.collect_minutes_outputs(session)
    real_replace = os.replace
    failed = []

    def fail_index(src, dst, **kwargs):
        if dst == "index.json" and not failed:
            failed.append(True)
            if after_publication:
                real_replace(src, dst, **kwargs)
            raise OSError("synthetic index publication failure")
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(boundary.os, "replace", fail_index)
    assert _register(session, files, {"skill_version": "failed-attempt"}) == []
    assert failed == [True]
    assert (version / "meta.json").read_bytes() == old_meta
    assert (minutes / "index.json").read_bytes() == old_index
    assert (version / "minutes.md").read_text(encoding="utf-8") == GOOD_MINUTES
    records = _register(session, files, {"skill_version": "retry"})
    assert len(records) == 1
    assert records[0]["trace"] == {"skill_version": "retry"}
    assert json.loads((minutes / "index.json").read_bytes())["versions"] == records
    assert _register(session, files) == records
    assert not list(minutes.rglob(".minutes-*.tmp"))


def test_batch_failure_does_not_publish_earlier_versions(tmp_path, monkeypatch):
    session, version = _session(tmp_path)
    second = version.parent / "v2"
    second.mkdir()
    (second / "minutes.md").write_text(GOOD_MINUTES + "\nsynthetic revision\n", encoding="utf-8")
    files = job.collect_minutes_outputs(session)
    real_write = boundary.MinutesArtifacts.write

    def fail_second(self, parts, name, data, **kwargs):
        if tuple(parts) == ("minutes", "v2") and name == "meta.json":
            raise OSError("synthetic second-version failure")
        return real_write(self, parts, name, data, **kwargs)

    monkeypatch.setattr(boundary.MinutesArtifacts, "write", fail_second)
    assert _register(session, files) == []
    assert not (version / "meta.json").exists()
    assert not (second / "meta.json").exists()
    assert not (version.parent / "index.json").exists()
    assert (version / "minutes.md").read_text(encoding="utf-8") == GOOD_MINUTES


def test_changed_or_forged_inventory_cannot_publish(tmp_path):
    session, version = _session(tmp_path)
    files = job.collect_minutes_outputs(session)
    (version / "minutes.md").write_bytes(b"synthetic replacement\n")
    assert _register(session, files) == []
    assert not (version / "meta.json").exists()
    assert not (version.parent / "index.json").exists()
    assert (version / "minutes.md").read_bytes() == b"synthetic replacement\n"
    files[0]["name"] = "../../outside.md"
    assert _register(session, files) == []


def test_index_repair_preserves_provenance_and_review_fallback_pointer(tmp_path):
    session, version = _session(tmp_path)
    first = _register(session, job.collect_minutes_outputs(session), {"skill_version": "original"})
    second = version.parent / "v2"
    second.mkdir()
    (second / "minutes.md").write_bytes(b"synthetic invalid review\n")
    files = job.collect_minutes_outputs(session)
    assert len(_register(session, files)) == 2
    job.set_current_minutes_version(version.parent, 1)
    records = _register(session, files, {"skill_version": "later"})
    assert records[0] == first[0]
    index_path = version.parent / "index.json"
    assert json.loads(index_path.read_bytes())["current_version"] == 1
    index_path.unlink()
    assert _register(session, files) == records
    assert json.loads(index_path.read_bytes())["versions"] == records


@pytest.mark.parametrize("entry", ["update", "current"])
def test_shared_index_writers_refuse_index_links(tmp_path, entry):
    session, version = _session(tmp_path)
    record = _register(session, job.collect_minutes_outputs(session))[0]
    index = version.parent / "index.json"
    index.unlink()
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    index.symlink_to(outside / "index.json")
    with pytest.raises(OSError):
        if entry == "update":
            job._update_minutes_index(version.parent, 1, record)
        else:
            job.set_current_minutes_version(version.parent, 1)
    assert _snapshot(outside) == before


@pytest.mark.parametrize("linked", ["meta", "index", "version", "minutes"])
def test_post_registration_trace_summary_respects_same_boundary(tmp_path, linked):
    from realminute.recording import _attach_trace_summary

    session, version = _session(tmp_path)
    _register(session, job.collect_minutes_outputs(session))
    minutes = version.parent
    old_meta = (version / "meta.json").read_bytes()
    old_index = (minutes / "index.json").read_bytes()
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    source_version, source_minutes = version, minutes
    if linked in ("meta", "index"):
        target = version / "meta.json" if linked == "meta" else minutes / "index.json"
        target.rename(target.with_name(target.name + ".held"))
        target.symlink_to(outside / target.name)
    else:
        original = version if linked == "version" else minutes
        held = original.with_name("held-" + original.name)
        original.rename(held)
        original.symlink_to(outside, target_is_directory=True)
        source_version = held if linked == "version" else held / "v1"
        if linked == "minutes":
            source_minutes = held
    _attach_trace_summary(session, 1, "actual_author", {"model": "synthetic"})
    meta_name = "meta.json.held" if linked == "meta" else "meta.json"
    index_name = "index.json.held" if linked == "index" else "index.json"
    assert (source_version / meta_name).read_bytes() == old_meta
    assert (source_minutes / index_name).read_bytes() == old_index
    assert _snapshot(outside) == before


def test_post_registration_trace_summary_preserves_provenance_on_success(tmp_path):
    from realminute.recording import _attach_trace_summary

    session, version = _session(tmp_path)
    _register(session, job.collect_minutes_outputs(session), {"skill_version": "original"})
    _attach_trace_summary(session, 1, "actual_review", {"model": "synthetic-review"})
    meta = json.loads((version / "meta.json").read_bytes())
    index = json.loads((version.parent / "index.json").read_bytes())
    assert meta["trace"]["skill_version"] == "original"
    assert meta["trace"]["actual_review"]["model"] == "synthetic-review"
    assert index["versions"][0]["trace"] == meta["trace"]


def test_unsupported_platform_is_explicit_and_has_no_writes(tmp_path, monkeypatch):
    session, version = _session(tmp_path)
    files = job.collect_minutes_outputs(session)
    monkeypatch.setattr(boundary.os, "supports_dir_fd", set())
    for operation in (lambda: job.collect_minutes_outputs(session), lambda: _register(session, files)):
        with pytest.raises(NotImplementedError, match="POSIX"):
            operation()
    assert not (version / "meta.json").exists()
    assert not (version.parent / "index.json").exists()


@pytest.mark.parametrize("linked", [False, True])
def test_shared_author_and_reviewer_registration_entry_points(tmp_path, linked):
    from realminute import recording

    session, version = _session(tmp_path)
    live = SimpleNamespace(session_dir=session, bundle_path=session / "bundle.md", minutes_current_version=0)
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    files = job.collect_minutes_outputs(session)
    if linked:
        (version / "meta.json").symlink_to(outside / "meta.json")
    with patch.object(recording, "_build_execution_trace", return_value={"skill_version": "synthetic"}):
        author = recording._collect_authoring_result(
            live, {"ok": True, "output_files": files}, {}, None, [], "synthetic", False, False,
            choice=authoring_choices.CATALOG["spark"])
    if linked:
        assert author["minutes_records"] == []
        assert author["author_error"]
        assert not (version.parent / "index.json").exists()
        (version / "meta.json").unlink()
        first = _register(session, files)[0]
    else:
        assert author["author_error"] is None
        assert author["current_version"] == 1
        first = author["minutes_records"][0]
    second = version.parent / "v2"
    second.mkdir()
    (second / "minutes.md").write_text(GOOD_MINUTES + "\nsynthetic review\n", encoding="utf-8")
    review_files = [f for f in job.collect_minutes_outputs(session) if f["version"] == 2]
    if linked:
        (second / "meta.json").symlink_to(outside / "meta.json")
    runner = SimpleNamespace(review=lambda *a, **k: {"ok": True, "output_files": review_files,
                                                  "review_model": "synthetic-review"})
    with patch.object(recording, "build_review_runner", return_value=runner), patch.object(
        recording, "_harvest_review_glossary", return_value={"learned": 0},
    ):
        reviewed = recording._run_review_pass(live, runner, [first], {}, {}, (), None, [], {},
            choice=authoring_choices.CATALOG["spark"])
    if linked:
        assert reviewed["records"] == []
        assert reviewed["review"]["error"]
        assert json.loads((version.parent / "index.json").read_bytes())["current_version"] == 1
    else:
        assert len(reviewed["records"]) == 1
        assert reviewed["review"]["current_version"] == 2
        assert reviewed["records"][0]["trace"]["review"]["model"] == "synthetic-review"
    assert _snapshot(outside) == before

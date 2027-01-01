from __future__ import annotations

import builtins
import os
import stat
import wave

import pytest

from realminute import fileio


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "minutes" / "v1" / "note.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"previous")
    return path


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_overwrites_publish_complete_distinct_writes_in_close_order(target, order):
    payloads = [b"A" * 16003, b"B" * 20663]
    streams = []
    try:
        for payload in payloads:
            stream = fileio.open_session_write(target)
            streams.append(stream)
            stream.write(payload)
            stream.flush()
            assert target.read_bytes() == b"previous"
        for index in order:
            streams[index].close()
            assert target.read_bytes() == payloads[index]
    finally:
        for stream in streams:
            stream.close()
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("body_fails", [False, True])
def test_close_in_context_waits_for_successful_exit(target, body_fails):
    pending = fileio.open_session_write(target)
    try:
        with pending as stream:
            stream.write(b"first writer")
            with fileio.open_session_write(target) as other:
                other.write(b"second writer")
            stream.close()
            stream.close()
            assert stream.closed
            assert target.read_bytes() == b"second writer"
            if body_fails:
                raise ValueError("body failed")
    except ValueError as error:
        assert body_fails and str(error) == "body failed"
    expected = b"second writer" if body_fails else b"first writer"
    assert target.read_bytes() == expected
    with fileio.open_session_write(target) as other:
        other.write(b"next writer")
    pending.close()
    assert target.read_bytes() == b"next writer"
    assert list(target.parent.iterdir()) == [target]


def test_overwrite_accepts_a_long_korean_filename(target):
    source = target.with_name(f"{'가' * 80}.md")
    source.write_bytes(b"original")
    path = target.parent.parent / source.name
    with source.open("rb") as original, fileio.open_session_write(path) as copy:
        copy.write(original.read())
    assert source.read_bytes() == path.read_bytes() == b"original"
    assert set(path.parent.iterdir()) == {target.parent, path}
    assert set(target.parent.iterdir()) == {target, source}


class FailingStream:
    def __init__(self, stream, operation, failure):
        self.stream = stream
        self.operation = operation
        self.failure = failure

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, data):
        if self.operation == "write":
            self.stream.write(data[:2])
            raise self.failure
        return self.stream.write(data)

    def flush(self):
        if self.operation == "flush":
            raise self.failure
        self.stream.flush()

    def close(self):
        if self.operation == "close":
            self.operation = None
            raise self.failure
        self.stream.close()


@pytest.mark.parametrize("operation", ["open", "write", "body", "flush", "fsync", "close", "replace", "busy"])
def test_overwrite_failure_preserves_current_file_and_another_writer(target, monkeypatch, operation):
    pending = fileio.open_session_write(target)
    pending.write(b"other writer")
    fileio.write_session_bytes(target, b"latest successful version")
    others = set(target.parent.iterdir()) - {target}
    assert len(others) == 1
    failure = PermissionError(13, "synthetic overwrite failure")
    attempts = []
    delays = []
    failed = None

    def fail(*args, **kwargs):
        attempts.append(args)
        raise failure

    def open_stream(*args, **kwargs):
        stream = builtins.open(*args, **kwargs)
        return FailingStream(stream, operation, failure)

    try:
        with monkeypatch.context() as patch:
            if operation == "open":
                real_open = os.open

                def open_exclusive(name, flags, *args, **kwargs):
                    if flags & os.O_EXCL:
                        fail(name)
                    return real_open(name, flags, *args, **kwargs)

                patch.setattr(os, "open", open_exclusive)
            if operation in ("write", "flush", "close"):
                patch.setattr(fileio, "open", open_stream, raising=False)
            if operation == "fsync":
                patch.setattr(os, "fsync", fail)
            if operation in ("replace", "busy"):
                patch.setattr(os, "replace", fail)
                patch.setattr(fileio.time, "sleep", delays.append)
            if operation == "busy":
                failure.winerror = 32
            with pytest.raises(PermissionError) as caught:
                failed = fileio.open_session_write(target)
                with failed as stream:
                    stream.write(b"partial version")
                    if operation == "body":
                        raise failure
            assert caught.value is failure
            if failed is not None:
                failed.close()
                assert failed.closed
            if operation == "replace":
                assert len(attempts) == 1 and not delays
            if operation == "busy":
                assert 1 < len(attempts) <= 10 and sum(delays) <= 1
        assert target.read_bytes() == b"latest successful version"
        assert set(target.parent.iterdir()) == {target, *others}
    finally:
        pending.close()
    assert target.read_bytes() == b"other writer"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("operation", ["write", "flush"])
def test_caught_stream_error_still_blocks_publication(target, monkeypatch, operation):
    failure = OSError("synthetic buffered I/O error")

    def open_stream(*args, **kwargs):
        return FailingStream(builtins.open(*args, **kwargs), operation, failure)

    monkeypatch.setattr(fileio, "open", open_stream, raising=False)
    with fileio.open_session_write(target) as stream:
        with pytest.raises(OSError) as caught:
            stream.write(b"partial")
            stream.flush()
        assert caught.value is failure
    stream.close()
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]


def test_overwrite_preserves_recording_and_edit_stream_operations(target):
    fileio.open_session_write(target).close()
    assert target.read_bytes() == b""
    frames = b"\x01\x02" * 40
    with fileio.open_session_write(target) as stream, wave.open(stream, "wb") as output:
        assert os.fstat(stream.fileno()).st_size == 0
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframesraw(frames[:20])
        output.writeframesraw(frames[20:])
        assert stream.tell() == 44 + len(frames)
        assert target.read_bytes() == b""
    with wave.open(str(target), "rb") as source:
        assert source.readframes(40) == frames
    with fileio.open_session_write(target, "w", encoding="cp1252") as stream:
        stream.write("é")
    with fileio.open_session_write(target, "ab") as stream:
        stream.write(b"ab")
    with fileio.open_session_write(target, "r+b") as stream:
        stream.seek(1)
        stream.write(b"X")
        stream.flush()
        assert target.read_bytes() == b"\xe9Xb"
    assert list(target.parent.iterdir()) == [target]


def test_overwrite_refuses_a_directory_and_replaces_only_the_hard_link(target):
    directory = target.with_name("other.md")
    directory.mkdir()
    with pytest.raises(OSError):
        fileio.open_session_write(directory)
    assert not list(directory.iterdir())
    original = target.with_name("original")
    os.link(target, original)
    with fileio.open_session_write(target) as stream:
        stream.write(b"replacement")
    assert original.read_bytes() == b"previous"
    assert target.read_bytes() == b"replacement"


@pytest.mark.skipif(os.name != "nt", reason="Windows does not share the destination for replacement")
def test_native_windows_open_reader_preserves_target_on_refused_overwrite(target):
    with target.open("rb") as reader:
        stream = fileio.open_session_write(target)
        stream.write(b"replacement")
        with pytest.raises(PermissionError):
            stream.close()
        stream.close()
        assert reader.read() == b"previous"
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only file attributes block replacement")
def test_native_windows_read_only_target_leaves_no_temporary(target):
    target.chmod(stat.S_IREAD)
    try:
        prior = target.stat()
        with pytest.raises(PermissionError) as caught:
            with fileio.open_session_write(target) as stream:
                stream.write(b"replacement")
        stream.close()
        assert caught.value.winerror == 5
        current = target.stat()
        assert os.path.samestat(prior, current)
        assert current.st_file_attributes == prior.st_file_attributes
        assert target.read_bytes() == b"previous"
        assert list(target.parent.iterdir()) == [target]
    finally:
        target.chmod(stat.S_IWRITE)

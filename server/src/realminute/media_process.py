import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time

FORMATS = "matroska,webm,ogg,wav,mp3,flac,mov,mp4,m4a,3gp,3g2,mj2,aac"
_local = None


def restrict_to(root):
    global _local
    _local = MediaProcesses(root)
    return _local


def run(command, **kwargs):
    if _local is None:
        return subprocess.run(command, **kwargs)
    return _local.run(command, **kwargs)


class MediaProcesses:
    def __init__(self, root):
        self.root = root.resolve()
        self.lock = threading.Lock()
        self.children = set()
        self.closed = False

    def check_path(self, name):
        path = Path(name)
        if not path.is_absolute() or not path.resolve().is_relative_to(self.root):
            raise ValueError("미디어 저장 위치를 확인하세요.")

    def restricted(self, command):
        args = list(map(os.fspath, command))
        if Path(args[0]).name == "nice":
            args = args[3:]
        if args[0] == "whisper-cli":
            for option in ("-f", "-of"):
                self.check_path(args[args.index(option) + 1])
            return args
        if args[0] not in ("ffprobe", "ffmpeg"):
            raise ValueError("지원하지 않는 미디어 도구입니다.")
        limits = ["-protocol_whitelist", "file", "-format_whitelist", FORMATS]
        if args[0] == "ffprobe":
            self.check_path(args[-1])
            return args[:1] + limits + args[1:]
        if args[-1] not in ("-", "pipe:1"):
            self.check_path(args[-1])
        inputs = [i for i, value in enumerate(args) if value == "-i"]
        if not inputs:
            raise ValueError("음성 파일이 필요합니다.")
        for i in reversed(inputs):
            if args[i + 1] == "anullsrc=r=48000:cl=mono" and args[i-2:i] == ["-f", "lavfi"]:
                continue
            self.check_path(args[i + 1])
            if args[i-2:i] == ["-f", "concat"]:
                if args[i-8:i-2] != ["-protocol_whitelist", "file", "-format_whitelist",
                                    "concat,matroska,webm", "-safe", "1"]:
                    raise ValueError("녹음 조각 목록을 확인하세요.")
                continue
            allowed = "s16le" if "s16le" in args[:i] else FORMATS
            args[i:i] = [*limits[:-1], allowed]
        return args

    @staticmethod
    def kill(proc):
        if proc.poll() is None:
            try:
                if os.name == "nt":
                    proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self):
        with self.lock:
            self.closed = True
            children = list(self.children)
        for proc in children:
            self.kill(proc)
            proc.wait()

    def run(self, command, *, timeout, check=False, should_cancel=None, **kwargs):
        args = self.restricted(command)
        kwargs.setdefault("stdin", subprocess.DEVNULL)
        with self.lock:
            if self.closed:
                raise OSError("서버를 종료하고 있습니다.")
            if os.name == "nt":
                if args[0] == "whisper-cli":
                    cwd = Path(args[args.index("-f") + 1]).parent
                    kwargs["cwd"] = cwd
                    for option in ("-m", "-f", "-of"):
                        position = args.index(option) + 1
                        args[position] = os.path.relpath(args[position], cwd)
                binary = shutil.which(args[0] + ".exe", path=os.environ["PATH"])
                if not binary:
                    raise FileNotFoundError(args[0])
                args[0] = binary
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                kwargs["start_new_session"] = True
            proc = subprocess.Popen(args, **kwargs)
            self.children.add(proc)
        try:
            deadline = time.monotonic() + timeout
            while True:
                if should_cancel and should_cancel():
                    raise InterruptedError
                remaining = deadline - time.monotonic()
                try:
                    out, err = proc.communicate(timeout=min(remaining, .25) if should_cancel else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if not should_cancel or time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(args, timeout) from None
            result = subprocess.CompletedProcess(args, proc.returncode, out, err)
            if check:
                result.check_returncode()
            return result
        finally:
            self.kill(proc)
            proc.wait()
            with self.lock:
                self.children.discard(proc)

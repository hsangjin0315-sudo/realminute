import ctypes
import os
import signal
import subprocess
import sys
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36


def _terminate(_signum, _frame):
    raise SystemExit(1)


def main(command: list[str]) -> int:
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        return 1
    signal.signal(signal.SIGTERM, _terminate)
    try:
        with subprocess.Popen(command) as process:
            try:
                return process.wait()
            except SystemExit:
                process.kill()
                raise
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pid = os.getpid()
        children = Path(f"/proc/self/task/{pid}/children")
        while pids := children.read_text().split():
            for child in pids:
                try:
                    os.kill(int(child), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            os.wait()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

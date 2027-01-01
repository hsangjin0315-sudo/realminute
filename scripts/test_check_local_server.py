import os
import select
import signal
import subprocess
import sys

import pytest

from scripts.check_local_server import stop_server, wait_for_origin


def test_partial_address_and_ignored_interrupt_are_bounded():
    program = (
        "import signal, time, sys\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "print('http://127.', end='', flush=True)\n"
        "time.sleep(60)"
    )
    proc = subprocess.Popen([sys.executable, "-I", "-c", program], stdout=subprocess.PIPE,
                            bufsize=0, start_new_session=True)
    try:
        assert select.select([proc.stdout], [], [], 5)[0]
        assert proc.stdout.readline() == b"ready\n"
        with pytest.raises(subprocess.TimeoutExpired):
            wait_for_origin(proc, timeout=.1)
        with pytest.raises(subprocess.TimeoutExpired):
            stop_server(proc, timeout=.1)
        assert proc.returncode == -signal.SIGKILL
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()


@pytest.mark.parametrize("code", [0, 7])
def test_shutdown_requires_success(code):
    proc = subprocess.Popen([sys.executable, "-I", "-c", f"raise SystemExit({code})"],
                            stdout=subprocess.PIPE)
    proc.wait(timeout=5)
    if code:
        with pytest.raises(subprocess.CalledProcessError) as error:
            stop_server(proc)
        assert error.value.returncode == code
    else:
        stop_server(proc)
    assert proc.stdout.closed

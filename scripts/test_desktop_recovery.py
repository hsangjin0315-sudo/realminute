from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("without_fcntl", [False, True])
def test_recovery_after_two_forced_exits(without_fcntl):
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-I", "-B", str(root / "scripts/check_desktop_recovery.py"), "--app", str(root)]
    if without_fcntl:
        command.append("--no-fcntl")
    subprocess.run(command, timeout=55, check=True)

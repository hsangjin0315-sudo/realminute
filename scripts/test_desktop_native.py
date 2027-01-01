from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("script, options", [
    ("check_desktop_submit.py", []),
    ("check_desktop_submit.py", ["--no-fcntl"]),
    ("check_desktop_artifacts.py", []),
])
def test_desktop_process_checks(script, options):
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-I", "-B", str(root / "scripts" / script),
                    "--app", str(root), *options], timeout=55, check=True)

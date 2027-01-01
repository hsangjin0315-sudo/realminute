#!/usr/bin/env python3
"""Usage: python3 apps/ios/Tests/run_recording_handoff_check.py   (needs swiftc)"""
from pathlib import Path
import subprocess
import sys
import tempfile

IOS = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory(prefix="rmios-handoff-") as folder:
        work = Path(folder)
        subprocess.run(["xcrun", "swiftc", "-module-cache-path", str(work / "modules"), "-o", str(work / "check"),
                        *[str(IOS / f"{name}.swift") for name in
                          ("Bridge", "Contract", "PersonalPCTrust", "LinkReconnectAdapter", "Vault", "SegmentUploader",
                           "Tests/recording_handoff_check")]], check=True)
        return subprocess.run([str(work / "check")], timeout=60).returncode


if __name__ == "__main__":
    sys.exit(main())

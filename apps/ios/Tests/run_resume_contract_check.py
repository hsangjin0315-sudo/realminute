#!/usr/bin/env python3
"""Usage: python3 apps/ios/Tests/run_resume_contract_check.py   (needs swiftc; no network, no keychain)"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

IOS = Path(__file__).resolve().parents[1]


def app_vault_scope():
    """App.swift needs UIKit, so only this function of it is compiled."""
    app = (IOS / "App.swift").read_text(encoding="utf-8")
    found = re.search(r"^    private static func pcVaultScope\(.*?^    }$", app, re.M | re.S)
    if not found:
        raise SystemExit("FAIL App.swift no longer has pcVaultScope; point this check at the new formula")
    return "import CryptoKit\nimport Foundation\nenum AppScope {\n" + found[0].replace("private ", "", 1) + "\n}\n"


def main():
    with tempfile.TemporaryDirectory(prefix="rmios-resume-") as folder:
        work = Path(folder).resolve()
        (work / "app_scope.swift").write_text(app_vault_scope(), encoding="utf-8")
        sources = [str(IOS / name) for name in
                   ("Contract.swift", "Vault.swift", "PersonalPCTrust.swift", "LinkReconnectAdapter.swift",
                    "SegmentUploader.swift", "PersonalPCServiceImpl.swift", "Tests/resume_contract_check.swift")]
        subprocess.run(["xcrun", "swiftc", "-module-cache-path", str(work / "modules"), "-o", str(work / "check"),
                        *sources, str(work / "app_scope.swift")], check=True)
        home = work / "home"
        home.mkdir()
        return subprocess.run([str(work / "check"), str(home)], timeout=60,
                              env={**os.environ, "HOME": str(home), "CFFIXED_USER_HOME": str(home)}).returncode


if __name__ == "__main__":
    sys.exit(main())

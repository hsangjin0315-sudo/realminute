import argparse
from datetime import datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
import sys
import zoneinfo


def check(app):
    runtime = app / "python"
    if sys.platform == "win32":
        assert sys.flags.isolated and Path(sys.executable).resolve().parent == runtime
        assert not zoneinfo.TZPATH, zoneinfo.TZPATH
    else:
        sys.path.insert(0, str(runtime))
        zoneinfo.reset_tzpath(())
    sys.path.insert(0, str(app / "server/src"))
    from realminute.recording.transcribing import normalize_time_zone

    spec = find_spec("tzdata")
    print("TZPATH", zoneinfo.TZPATH, "tzdata", spec.origin if spec else None)
    assert spec and Path(spec.origin).resolve().is_relative_to(runtime)
    for name, winter, summer in (("Asia/Seoul", 9, 9), ("UTC", 0, 0), ("America/New_York", -5, -4)):
        assert normalize_time_zone(name) == name
        zone = zoneinfo.ZoneInfo(name)
        for month, hours in ((1, winter), (7, summer)):
            assert datetime(2026, month, 15, 12, tzinfo=zone).utcoffset() == timedelta(hours=hours)
        print("PASS", name, winter, summer)
    assert normalize_time_zone("Invalid/Zone") is None
    print("PASS invalid zone rejected")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, required=True)
    check(parser.parse_args().app.resolve())

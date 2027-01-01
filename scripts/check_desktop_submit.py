import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def wait_for(path, child):
    deadline = time.monotonic() + 20
    while not path.exists():
        if child.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f"Child did not reach {path.name}")
        time.sleep(.02)


def stop_child(child):
    if child.poll() is None:
        child.kill()
    child.wait(timeout=10)


def exercise(app, root, mode):
    sys.path.insert(0, str(app / "server/src"))
    from realminute import job

    if mode == "hold":
        with job._SubmitFileLock(root):
            (root / "held").touch()
            time.sleep(60)
        return
    if mode in ("one", "two"):
        runner = job.SingleJobRunner(job.JobStore(root))
        try:
            (root / (mode + ".ready")).touch()
            def execute():
                (root / (mode + ".running")).touch()
                time.sleep(60)

            record, created = runner.submit("synthetic", "minutes", {}, lambda _: execute,
                                            on_accept=lambda: time.sleep(.3))
            result = root / (mode + ".result")
            result.write_text(json.dumps([record["job_id"], created]))
            result.replace(root / mode)
            time.sleep(60)
        finally:
            runner.close(timeout=5)
        return

    with ExitStack() as cleanup:
        def spawn(role):
            child = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                      "--app", str(app), "--child", role, "--root", str(root),
                                      *(["--no-fcntl"] if job.fcntl is None else [])])
            cleanup.callback(stop_child, child)
            return child

        owner = spawn("hold")
        wait_for(root / "held", owner)
        start = time.monotonic()
        try:
            with job._SubmitFileLock(root, timeout=.2):
                raise AssertionError("Concurrent submit lock acquired")
        except TimeoutError:
            assert .19 <= time.monotonic() - start < 3
        workers = {role: spawn(role) for role in ("one", "two")}
        for role, child in workers.items():
            wait_for(root / (role + ".ready"), child)
        time.sleep(.4)
        assert not list(root.glob("*.json"))
        stop_child(owner)
        for role, child in workers.items():
            wait_for(root / role, child)
        a, b = [json.loads((root / role).read_text()) for role in workers]
        print("submit results", a, b, "exit codes", [c.poll() for c in workers.values()], flush=True)
        assert all(c.poll() is None for c in workers.values())
        for role, result in zip(workers, (a, b)):
            if result[1]:
                wait_for(root / (role + ".running"), workers[role])
        jobs = [json.loads(path.read_bytes()) for path in root.glob("*.json")]
        for item in jobs:
            print("job", item["job_id"], item["stage"], item["owner_pid"],
                  job._pid_alive(item["owner_pid"]), item["error"], flush=True)
        assert a[0] == b[0] and sorted([a[1], b[1]]) == [False, True], (a, b)
        assert len(jobs) == 1 and jobs[0]["stage"] == "running"
        assert job._pid_alive(jobs[0]["owner_pid"])
        with job._SubmitFileLock(root, timeout=1):
            print("PASS timeout, owner termination, two submitters, one job, reacquisition", flush=True)
    print("PASS process cleanup", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--no-fcntl", action="store_true")
    parser.add_argument("--child", choices=("hold", "one", "two"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1)
    args = parser.parse_args()
    if args.no_fcntl:
        sys.modules["fcntl"] = None
    if args.child:
        exercise(args.app.resolve(), args.root, args.child)
    else:
        for _ in range(args.repeat):
            with tempfile.TemporaryDirectory() as work:
                exercise(args.app.resolve(), Path(work), None)

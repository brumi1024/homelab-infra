"""The parts of `make agent-test` side by side: shellcheck of the files given as arguments, the shell suites, and every test_*.py beside this file."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
PARTS = {
    "shellcheck": ["shellcheck", *sys.argv[1:]],
    **{name: ["bash", str(HERE / name)] for name in ("dispatch-test.sh", "ssh-test.sh")},
    **{path.name: [sys.executable, "-m", "unittest", "discover", "-s", str(HERE), "-p", path.name] for path in sorted(HERE.glob("test_*.py"))},
}


def run(name: str) -> bool:
    begun = time.monotonic()
    try:
        done = subprocess.run(PARTS[name], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        passed, output = done.returncode == 0, done.stdout
    except OSError as error:
        passed, output = False, f"{error}\n"
    # One write, so that parts which end together do not mix.
    sys.stdout.write(f"== {name}: {'passed' if passed else 'FAILED'} in {time.monotonic() - begun:.1f} s\n{output}")
    sys.stdout.flush()
    return passed


# From Python 3.13 on, the processors that this process may use.
pool = ThreadPoolExecutor(getattr(os, "process_cpu_count", os.cpu_count)() or 1)
try:
    # The longest part starts first, so that the others run beside it.
    jobs = {pool.submit(run, name): name for name in sorted(PARTS, key=lambda name: name != "test_units.py")}
    failed = [jobs[job] for job in as_completed(jobs) if not job.result()]
finally:
    pool.shutdown(cancel_futures=True)
sys.exit(f"agent-test: failed: {', '.join(failed)}" if failed else None)

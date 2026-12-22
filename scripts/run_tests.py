"""Run each test_*.py module of a directory in its own process, up to four at once.

A failed module prints its whole output. The run fails when a module fails, ends
without a unittest summary, or when no test ran.
"""

import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

JOBS = min(4, os.cpu_count() or 1)
ROOT = Path(__file__).resolve().parents[1]


def run(module: Path) -> tuple[Path, subprocess.CompletedProcess, float]:
    start = time.monotonic()
    done = subprocess.run(
        # -u: a module that crashes must not take its buffered output with it.
        [sys.executable, "-u", "-m", "unittest", "discover", "-s", str(module.parent), "-p", module.name],
        # The working directory is on the child's sys.path, so it decides which checkout is under test.
        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace",
    )
    return module, done, time.monotonic() - start


def last(pattern: str, text: str) -> int | None:
    found = re.findall(pattern, text, re.MULTILINE)
    return int(found[-1]) if found else None


def main(argv: list[str]) -> int:
    directory = Path(argv[0]).resolve() if argv else ROOT / "tests"
    # Largest first, so that a long module does not start last.
    modules = sorted(directory.glob("test_*.py"), key=lambda path: (-path.stat().st_size, path.name))
    start = time.monotonic()
    total = skipped = 0
    failed = []
    with ThreadPoolExecutor(JOBS) as pool:
        try:
            for future in as_completed([pool.submit(run, module) for module in modules]):
                module, done, seconds = future.result()
                ran = last(r"^Ran (\d+) tests? in ", done.stdout)
                total += ran or 0
                skipped += last(r"^(?:OK|FAILED|NO TESTS RAN) \(.*skipped=(\d+)", done.stdout) or 0
                if done.returncode == 0 and ran is not None:
                    print(f"ok      {module.name}: {ran} tests, {seconds:.1f}s", flush=True)
                else:
                    failed.append(module.name)
                    print(f"FAILED  {module.name}: exit {done.returncode}\n{done.stdout}", flush=True)
        except KeyboardInterrupt:
            # Leaving the pool would otherwise still start every queued module.
            pool.shutdown(cancel_futures=True)
            raise
    print(f"Ran {total} tests from {len(modules)} modules in {time.monotonic() - start:.1f}s, {skipped} skipped")
    if failed:
        print(f"FAILED: {', '.join(sorted(failed))}")
    return 1 if failed or not total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

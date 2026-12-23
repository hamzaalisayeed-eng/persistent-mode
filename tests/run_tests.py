"""Run every test, in small batches shared by three workers. Usage: python tests/run_tests.py"""
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKERS, BATCH = 3, 6


def names(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from names(test)
        else:
            yield test.id()          # an import failure appears here as a failing test, not a gap


def run(batch):
    out = subprocess.run([sys.executable, "-m", "unittest", *batch], cwd=HERE, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=300, env={**os.environ, "PYTHONUTF8": "1"})
    return batch, out.returncode, out.stderr


if __name__ == "__main__":
    began = time.time()
    sys.path.insert(0, str(HERE))
    loader = unittest.TestLoader()
    found = sorted(names(loader.discover(str(HERE))))
    # Slow supervisor tests go first so that no worker is left with a long tail.
    found.sort(key=lambda name: not name.startswith("test_supervisor"))
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(run, [found[i:i + BATCH] for i in range(0, len(found), BATCH)]))
    ran = sum(int(line.split()[1]) for _, _, text in results for line in text.splitlines()
              if line.startswith("Ran "))
    failed = [(batch, text) for batch, code, text in results if code]
    for batch, text in failed:
        print(f"== FAILED in: {' '.join(batch)}\n{text.strip()[-6000:]}\n")
    complete = ran == len(found) and ran > 0
    print(f"{ran} of {len(found)} tests ran, {len(failed)} failing batch(es), {time.time() - began:.0f}s")
    sys.exit(bool(failed) or not complete)

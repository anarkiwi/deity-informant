"""Where a test run's heap grows: each test's writable private memory after it, per worker.

As a pytest plugin (``-p heapwatch``, ``$HEAPWATCH`` a directory) each test appends its
``VmData`` (what ``RLIMIT_DATA`` bounds) and ``VmRSS`` to ``$HEAPWATCH/<worker>.jsonl``;
``python tools/heapwatch.py DIR`` ranks the tests by the data each left behind.
"""

import argparse
import collections
import json
import os
import pathlib

DIR = "HEAPWATCH"


def status():
    """``(VmData, VmRSS)`` of this process in bytes."""
    got = {}
    with open("/proc/self/status", encoding="ascii") as fh:
        for line in fh:
            key, _, rest = line.partition(":")
            if key in ("VmData", "VmRSS"):
                got[key] = int(rest.split()[0]) * 1024
    return got["VmData"], got["VmRSS"]


def pytest_runtest_logfinish(nodeid, location):  # pylint: disable=unused-argument
    """Append the memory this process holds after test ``nodeid``."""
    out = os.environ.get(DIR)
    if not out:
        return
    data, rss = status()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    path = pathlib.Path(out) / f"{worker}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"test": nodeid, "data": data, "rss": rss}) + "\n")


def test_name(nodeid):
    """``nodeid`` without its parameters."""
    return nodeid.split("[", 1)[0]


def rank(directory, top=25):
    """``(test, data growth summed over the workers)`` largest first, and each worker's peak."""
    growth, peaks = collections.Counter(), {}
    for path in sorted(pathlib.Path(directory).glob("*.jsonl")):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        last = rows[0]["data"] if rows else 0
        for row in rows:
            growth[test_name(row["test"])] += row["data"] - last
            last = row["data"]
        peaks[path.stem] = max((r["data"] for r in rows), default=0)
    return growth.most_common(top), sorted(peaks.items(), key=lambda kv: -kv[1])


def main(argv=None):
    """CLI: rank a run's tests by the heap they left behind."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    ap.add_argument("directory", type=pathlib.Path)
    ap.add_argument("--top", type=int, default=25)
    args = ap.parse_args(argv)
    growth, peaks = rank(args.directory, args.top)
    for test, grew in growth:
        print(f"{grew / 2**20:10.1f} MiB  {test}")
    for worker, peak in peaks:
        print(f"peak {worker}: {peak / 2**20:.1f} MiB")


if __name__ == "__main__":
    main()

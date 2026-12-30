"""Isolated replay of a single initialized C lift with GCC coverage and UBSan."""

import ctypes
import json
import subprocess
import sys
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from ..cgen import harness
from ..cgen.infojson import plain


class AuditError(AssertionError):
    """A replay failure with a stable classification for aggregation."""

    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


def bindings(storage, live):
    """Physical offsets for every copy of a certified live machine byte."""
    locations = defaultdict(list)
    classified, immutable = set(), set()
    targets = sorted(live)
    for row in storage.values():
        if row["kind"] == "struct":
            continue
        for group in row.get("role_addresses", {}).values():
            classified.update(group)
        start = row["address"]
        if "addresses" in row:
            points = enumerate(row["addresses"])
        else:
            runs = row.get("access_runs") or row["runs"]
            points = (
                (a - start, a)
                for lo, stop in runs
                for a in targets[bisect_left(targets, lo) : bisect_left(targets, stop)]
            )
        holes = row.get("padding", ())
        for i, address in points:
            if address in live and not any(lo <= address <= hi for lo, hi in holes):
                locations[row["backing"]].append((i + row["offset"], address))
                if not row["mutable"]:
                    immutable.add(address)
    mapped = {a for pairs in locations.values() for _, a in pairs}
    return {name: (storage[name]["bytes"], pairs) for name, pairs in locations.items()}, {
        "live_bytes": len(live),
        "immutable_live_bytes": len(immutable),
        "checked_live_bytes": len(mapped),
        "unmapped_live_bytes": len(live - mapped),
        "classified_live_bytes": len(mapped & classified),
    }


class Boundaries:
    """Compare carried state after init and each play, retaining play PC frequencies."""

    def __init__(self, lib, locations):
        self.views = []
        for name, (size, pairs) in locations.items():
            try:
                raw = (ctypes.c_uint8 * size).in_dll(lib, name)
            except ValueError as exc:
                raise AuditError("missing_symbol", str(exc)) from exc
            offsets, addresses = np.asarray(pairs, dtype=np.intp).T
            self.views.append((np.ctypeslib.as_array(raw), offsets, addresses))
        self.visits = Counter()
        self.totals = Counter(io_reads_checked=0, io_writes_checked=0, reference_instructions=0)

    def __call__(self, n, ref, result, events):
        if result["halt"] != "return":
            raise AssertionError((n, result["halt"]))
        ram = np.frombuffer(ref, np.uint8)
        for view, offsets, addresses in self.views:
            got, want = view[offsets], ram[addresses]
            if not np.array_equal(got, want):
                i = np.argmax(got != want)
                raise AuditError(
                    "ram_mismatch",
                    f"call {n}, RAM ${addresses[i]:04x}: got {got[i]}, expected {want[i]}",
                )
        pcs = result["pcs"]
        self.totals["reference_instructions"] += len(pcs)
        if n:
            self.visits.update(pcs)
        writes = sum(w for _, _, w in events)
        self.totals["io_writes_checked"] += writes
        self.totals["io_reads_checked"] += len(events) - writes


def _run(src, obj, image, locations, **kwargs):
    """Run each instrumented binary with a fresh device image and initialized data."""
    calls = []
    for flags in (("-fsanitize=undefined", "-fno-sanitize-recover=all"), ("--coverage",)):
        subprocess.run(["gcc", *harness.CFLAGS, *flags, "-c", src, "-o", obj], check=True)
        lib = harness.build(obj, obj.with_suffix(".so"), (*harness.CFLAGS, *flags))
        audit = Boundaries(lib, locations)
        calls.append(harness.replay(lib, bytes.fromhex(image), observe=audit, **kwargs))
    return dict(audit.totals, checked_calls=calls[1], sanitized_calls=calls[0]), audit.visits


def coverage(files, src, guards):
    """GCC instrumentable blocks and reported edges in the generated C unit."""
    files = [f for f in files if Path(f["file"]).resolve() == src.resolve()]
    if len(files) != 1:
        raise ValueError(f"missing or ambiguous gcov unit {src}")
    unit = files[0]
    edges = [edge for line in unit["lines"] for edge in line["branches"]]
    executed = {line["line_number"] for line in unit["lines"] if line["count"]}
    return {
        "blocks": sum(f["blocks"] for f in unit["functions"]),
        "blocks_covered": sum(f["blocks_executed"] for f in unit["functions"]),
        "edges": len(edges),
        "edges_covered": sum(e["count"] > 0 for e in edges),
        "guard_lines": len(guards),
        "guard_lines_covered": len(guards & executed),
    }


def replay(result, image, entries, calls, volatile, proof, sensitive, guards):
    """Profile a single-state init/play workload in an isolated interpreter."""
    if len(proof.certificates) != 1 or len(result.info["inventory"]["layouts"]) != 1:
        raise ValueError("audit requires one initial state")
    live = set(proof.certificates[0]["own"]["live"])
    locations, state = bindings(result.info["inventory"]["layouts"][0]["storage"], live)
    if state["unmapped_live_bytes"]:
        mapped = {a for _, pairs in locations.values() for _, a in pairs}
        result.info["inventory"]["unmapped_live_addresses"] = sorted(live - mapped)
    src = result.path.resolve()
    with TemporaryDirectory(dir=src.parent) as work:
        obj = Path(work) / "profile.o"
        job = {
            "src": src,
            "obj": obj,
            "image": bytes(image).hex(),
            "locations": locations,
            "pcs": {name: pc for pc, name in entries},
            "calls": calls,
            "volatile": volatile,
            "sensitive": sensitive,
            "noarg": ["init"],
            "status": result.info["status"],
        }
        process = subprocess.run(
            [sys.executable, "-m", "deity_informant.smc.audit"],
            input=json.dumps(plain(job)),
            text=True,
            capture_output=True,
            check=False,
        )
        if process.returncode:
            raise RuntimeError(f"instrumented replay exited {process.returncode}: {process.stderr}")
        response = json.loads(process.stdout)
        if "failure" in response:
            raise AuditError(response["failure"], response["detail"])
        totals, counts = response
        data = subprocess.check_output(["gcov", "-jbut", obj], text=True)
        measured = coverage(json.loads(data)["files"], src, guards)
    return {**totals, **state, **measured}, Counter({int(k): v for k, v in counts.items()})


if __name__ == "__main__":
    request = json.load(sys.stdin)
    request["obj"] = Path(request["obj"])
    try:
        print(json.dumps(_run(**request)))
    except AuditError as error:
        print(json.dumps({"failure": error.category, "detail": str(error)}))

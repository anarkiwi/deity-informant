"""Inspect and replay the executable MLIR handed to the standalone compiler."""

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path

from deity_informant_emitc import locations as locs
from deity_informant_emitc import emit

from . import portable_origins

_captures = ContextVar("captures", default=None)


@contextmanager
def capture():
    """Save each translation's initialized modules for inspection or independent replay."""
    records = []
    token = _captures.set(records)
    try:
        yield records
    finally:
        _captures.reset(token)


def record(modules):
    """Publish executable modules to the active observer."""
    if (records := _captures.get()) is not None:
        records.append(modules)


def view_coverage(modules):
    """Check the byte origins and surviving C sites of each executable module."""
    results = []
    for row in modules:
        text = row["module"]
        if hashlib.sha256(text.encode()).hexdigest() != row["sha256"]:
            raise ValueError("MLIR digest mismatch")
        origins = portable_origins.Origins(text).report()
        unit = emit(text)
        locations = {locs.tag(loc) for sites in unit.source_map.values() for loc in sites}
        result = {"state": row["state"]}
        for kind, sites in origins.items():
            result[kind] = {
                "considered": len(sites),
                "missing": [i for i in sites if locs.encode(kind, i) not in locations],
            }
        result["unknown_words"] = [
            i for i, v in origins["words"].items() if v["composition"] == "unknown"
        ]
        results.append(result)
    return results


def main(argv=None):
    """Audit a JSON file containing one capture."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modules", type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(view_coverage(json.loads(args.modules.read_text(encoding="utf-8")))))


if __name__ == "__main__":
    main()

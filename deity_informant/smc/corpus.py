"""Build a reproducible regression corpus from measured lift signatures."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from tqdm import tqdm

from ..cgen.infojson import plain
from .exercise import exercise
from .playroutine import Case, cases


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _target(paths):
    wanted = set()
    for path in paths:
        data = _read(path)
        wanted.update(data.get("inventory", data)["signatures"])
    return wanted


def _run(inputs, wanted):
    covered = set()
    retained = []
    failed = []
    for case, expected in tqdm(inputs, unit="routine"):
        try:
            report = exercise(case)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            failed.append({"case": asdict(case), "error": f"{type(exc).__name__}: {exc}"})
            continue
        observed = set(report["signatures"])
        new = observed - covered
        covered.update(new)
        if expected is not None and observed != set(expected):
            failed.append(
                {
                    "case": asdict(case),
                    "missing": sorted(set(expected) - observed),
                    "added": sorted(observed - set(expected)),
                }
            )
        if new or expected is not None:
            retained.append({"case": asdict(case), "new": sorted(new), "inventory": report})
    return {
        "schema": 1,
        "attempted": len(inputs),
        "retained": retained,
        "failed": failed,
        "signatures": sorted(covered),
        "matched": sorted(wanted & covered),
        "missing": sorted(wanted - covered),
    }


def main(argv=None):
    """Write a corpus or check a saved corpus against the current translator."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--rounds", type=int, default=0)
    parser.add_argument("--target", type=Path, action="append", default=[])
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    wanted = _target(args.target)
    if args.replay:
        old = _read(args.replay)
        inputs = [(Case(**row["case"]), row["inventory"]["signatures"]) for row in old["retained"]]
        inputs.extend((Case(**row["case"]), None) for row in old["failed"] if "error" in row)
        wanted.update(old["matched"] + old["missing"])
    else:
        inputs = [(case, None) for case in cases(args.seed, args.rounds)]
    result = _run(inputs, wanted)
    if not args.replay:
        result.update(seed=args.seed, rounds=args.rounds)
    args.out.write_text(
        json.dumps(plain(result), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        f"{len(inputs)} attempted, {len(result['retained'])} retained, "
        f"{len(result['failed'])} failed, {len(result['matched'])}/{len(wanted)} target signatures"
    )
    return int(bool(result["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())

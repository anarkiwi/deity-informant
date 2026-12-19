"""Fold attribution of one lift's ``info.json``, or the fold changes between two (docs/folds.md).

With one, each set of copies the fold considered, folded or apart with why; with two, the sets
whose fold state differs, exiting 1 when any does. ``--json`` prints the records.
"""

import argparse
import json
import pathlib
import sys

from tqdm import tqdm

from deity_informant.cgen import folds

USAGE = 2


def load(path):
    """The fold records of the ``info.json`` at ``path``."""
    info = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    return info["provenance"]["classes"]


def main(argv=None):
    """Print the fold records of one lift, or the changes between two; the exit code."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("info", nargs="+", type=pathlib.Path, help="one or two info.json")
    ap.add_argument("--json", action="store_true", help="print JSON records")
    args = ap.parse_args(argv)
    if len(args.info) > 2:
        ap.print_usage(sys.stderr)
        return USAGE
    try:
        recs = [load(p) for p in tqdm(args.info, desc="info", unit="lift", leave=False)]
    except (OSError, KeyError, ValueError) as e:
        print(f"folds.py: {e}", file=sys.stderr)
        return USAGE
    if len(recs) == 1:
        if args.json:
            print(json.dumps({"schema": folds.SCHEMA, "classes": recs[0]}, indent=1))
        else:
            print("\n".join(folds.lines(recs[0])))
        return 0
    changed = folds.diff(*recs)
    if args.json:
        a, b = (str(p) for p in args.info)
        print(json.dumps({"schema": folds.SCHEMA, "a": a, "b": b, "folds": changed}, indent=1))
    else:
        for c in changed:
            entries = ",".join(f"${e:04X}" for e in c["class"])
            print(f"{entries}: {c['from']} -> {c['to']} ({c['rule']['a']} -> {c['rule']['b']})")
    return 1 if changed else 0


if __name__ == "__main__":
    sys.exit(main())

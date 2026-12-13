"""The command line of a generated-source tool: write its output, or with ``--check`` fail
where the checked-in file is stale."""

from __future__ import annotations

import argparse
import sys


def main(argv, doc, generate, out, tool) -> int:
    """Write ``generate()`` to ``out``, or with ``--check`` return 1 where ``out`` differs
    from it; ``doc`` the tool's docstring, ``tool`` its path for the message."""
    ap = argparse.ArgumentParser(description=doc.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the checked-in file is stale")
    args = ap.parse_args(argv)
    src = generate()
    if args.check:
        if not out.exists() or out.read_text() != src:
            print("%s is stale; run %s" % (out, tool), file=sys.stderr)
            return 1
        return 0
    out.write_text(src)
    return 0

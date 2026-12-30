"""Every program the native lifter returns, kept as a reference and diffed against one.

As a pytest plugin (``-p liftref`` with ``$LIFTREF_DUMP`` set) each ``lift_program`` and
``lift_many`` result is written under ``$LIFTREF_DUMP`` as JSON of its public attributes,
named by the digest of the call's arguments. ``diff`` compares two such directories.
"""

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys

from tqdm import tqdm

from cgenref import canonical, diff, digest

DUMP = "LIFTREF_DUMP"
HERE = pathlib.Path(__file__).resolve().parent
# Run state, not the lift: set or counted by calls after it.
SKIP = {"backend", "deopts", "guard_evals"}
USAGE = """
  liftref.py gen out/ref tests/test_wholeprog.py   # on the reference build
  liftref.py gen out/new tests/test_wholeprog.py   # on the changed build
  liftref.py diff out/ref out/new
"""


def snapshot(prog):
    """``prog``'s public, non-callable attributes by name, JSON-ready."""
    out = {}
    for name in dir(prog):
        if name.startswith("_") or name in SKIP:
            continue
        try:
            v = getattr(prog, name)
        except Exception as e:  # pylint: disable=broad-exception-caught
            v = f"raised {type(e).__name__}"
        if not callable(v):
            out[name] = canonical(v)
    return out


def write(out, args, progs):
    """``out/<digest of args>.json`` holding the snapshots of ``progs``."""
    h = hashlib.sha256()
    digest(h, args)
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps([snapshot(p) for p in progs], indent=1, sort_keys=True)
    (out / f"{h.hexdigest()[:24]}.json").write_text(text + "\n", encoding="utf-8")


def wrap(native, out):
    """Patch ``native``'s lift entry points to dump into ``out``; returns the undo."""
    inner = {n: getattr(native, n) for n in ("lift_program", "lift_many")}

    def one(*a, **kw):
        p = inner["lift_program"](*a, **kw)
        kw.pop("session", None)
        write(out, ("lift_program", a, kw), [p])
        return p

    def many(*a, **kw):
        ps = inner["lift_many"](*a, **kw)
        write(out, ("lift_many", a, kw), ps)
        return ps

    native.lift_program, native.lift_many = one, many
    return lambda: [setattr(native, n, f) for n, f in inner.items()]


def gen(out, tests, jobs, root):
    """Run ``tests`` under the plugin, dumping into ``out/progs``."""
    path = os.pathsep.join(filter(None, [str(HERE), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, DUMP: str(pathlib.Path(out).resolve() / "progs"), "PYTHONPATH": path}
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "liftref", "-p", "no:cacheprovider"]
    cmd += ["-n", str(jobs), *tests]
    print(" ".join(cmd), flush=True)
    return subprocess.run(cmd, env=env, cwd=root, check=False).returncode


def count(d):
    return sum(1 for _ in tqdm(pathlib.Path(d).glob("progs/*.json"), desc="count", leave=False))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, epilog=USAGE, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("gen")
    p.add_argument("out")
    p.add_argument("tests", nargs="*", default=["tests"])
    p.add_argument("-j", "--jobs", default="auto")
    p.add_argument("--root", default=str(HERE.parent))
    p = sub.add_parser("diff")
    p.add_argument("ref")
    p.add_argument("new")
    args = ap.parse_args(argv)
    if args.cmd == "gen":
        gen(args.out, args.tests, args.jobs, args.root)
        print(f"{count(args.out)} programs")
        return 0
    return min(diff(pathlib.Path(args.ref), pathlib.Path(args.new), glob="progs/*"), 1)


def pytest_configure(config):
    """Plugin entry: with ``$LIFTREF_DUMP`` set, every native lift is dumped there."""
    out = os.environ.get(DUMP)
    if not out:
        return
    from deity_informant import _native  # pylint: disable=import-outside-toplevel

    config.add_cleanup(wrap(_native, pathlib.Path(out)))


if __name__ == "__main__":
    sys.exit(main())

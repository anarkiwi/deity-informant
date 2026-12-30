"""Sweep the guard-fuzz generator over many seeds in parallel; print failing seeds.

python tools/fuzzsweep.py --seeds 0 6000 --jobs 36
"""

import argparse
import importlib
import os
import sys
from functools import partial

from deity_informant import batch, wholeprog

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tests"))


def run(seed, backend="jit", module="test_guard_fuzz"):
    """The first failure of ``seed`` over both cycle modes, or None."""
    mod = importlib.import_module(module)
    t = next(v for k, v in vars(mod).items() if k.startswith("test_") and callable(v))

    previous = wholeprog.BACKEND
    wholeprog.BACKEND = backend
    try:
        for cycles in (False, True):
            t(seed, cycles)
    except Exception as e:  # pylint: disable=broad-exception-caught
        return seed, cycles, repr(e)[:200]
    finally:
        wholeprog.BACKEND = previous
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", type=int, nargs=2, default=[0, 6000])
    ap.add_argument("--backend", choices=["jit", "interp"], default="jit")
    ap.add_argument("--module", default="test_guard_fuzz")
    batch.add_arguments(ap)
    a = ap.parse_args(argv)
    worker = partial(run, backend=a.backend, module=a.module)
    results = batch.run(worker, range(*a.seeds), args=a, unit="seed", ordered=False)
    bad = sorted(r for r in results if r)
    for r in bad:
        print(r)
    print("failing seeds:", [r[0] for r in bad])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

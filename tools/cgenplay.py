"""Translate a program with ``deity_informant.cgen`` and run the C against the reference.

``python tools/cgenplay.py FILE --org ORG --entry PC:NAME ... --volatile LO-HI
[--calls NAME:A*N,...] [--overrun zero|last] [--proof] [-o DIR]``: the command line of
:func:`deity_informant.cgen.harness.translate_and_replay`, with the ``.c``'s metrics
(``tools/cmetrics.py``) and the translation's timings.
"""

import argparse
import sys
from pathlib import Path

import cmetrics
from deity_informant.cgen import harness
from deity_informant.cgen.__main__ import addr_range


def main(argv=None):
    """Command line: translate, compile, replay and report."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file")
    ap.add_argument("--org", type=lambda s: int(s, 0), required=True, help="load address of FILE")
    ap.add_argument(
        "--loaded", type=addr_range, help="LO-HI (HI exclusive): the program's bytes in FILE"
    )
    ap.add_argument("--entry", action="append", default=[], help="PC:NAME")
    ap.add_argument(
        "--volatile", action="append", type=addr_range, default=[], help="LO-HI (HI exclusive)"
    )
    ap.add_argument("--sensitive", action="append", default=[], type=lambda s: int(s, 0))
    ap.add_argument("--calls", default="", help="NAME:A*N,...")
    ap.add_argument("--init", help="NAME of the entry called once, first")
    ap.add_argument("-o", "--out", default=".", help="directory for the .c, .h and library")
    ap.add_argument(
        "--overrun", choices=("trap", "zero", "last"), default="trap", help="cgen overrun"
    )
    ap.add_argument(
        "--proof", action="store_true", help="certify the entries' run facts and lift with them"
    )
    args = ap.parse_args(argv)
    body = Path(args.file).read_bytes()
    image = bytearray(0x10000)
    image[args.org : args.org + len(body)] = body
    entries = [(int(pc, 0), name) for pc, name in (e.split(":") for e in args.entry)]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        r = harness.translate_and_replay(
            image,
            entries,
            args.volatile,
            harness.parse_calls(args.calls, {name for _, name in entries}),
            out / Path(args.file).stem,
            init=args.init,
            sensitive=args.sensitive,
            loaded=args.loaded or (args.org, args.org + len(body)),
            overrun=args.overrun,
            proof=args.proof,
        )
    except ValueError as e:
        raise SystemExit(str(e)) from e
    info = r.info
    print(cmetrics.table([str(r.path)]))
    print(f"\n.c bytes {len(r.c)}, .h bytes {len(r.h)}, regions {len(info['regions'])}")
    jumps = {f"0x{pc:04X}": [f"0x{t:04X}" for t in ts] for pc, ts in sorted(info["jumps"].items())}
    traps = {k: (key[0], f"0x{key[1]:04X}") for k, key in sorted(info["traps"].items())}
    print(f"jumps from the code {jumps}; traps {traps}")
    print(f"structure {info['structure']}")
    stages = ", ".join(f"{k} {v:.3f} s" for k, v in info["times"].items())
    print(f"translate {r.seconds:.3f} s ({stages})", flush=True)
    phases = ", ".join(f"{k} {v:.3f} s" for k, v in info["phase_times"].items())
    print(f"lift phases: {phases}", flush=True)
    if r.attributed is None:
        print(f"{r.calls} calls identical to the reference")
        return 0
    a = r.attributed
    hits = ", ".join(f"${pc:04X} from call {n}" for pc, n in sorted(a.hits.items()))
    print(f"{r.calls} calls as the original under the accepted overrun sites' rules ({hits})")
    print(f"{len(a.differ)} calls differ from the original: {len(a.by_site)} accesses by one site")
    print(f"alone, {len(a.joint)} by the sites together")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Translate a program with ``deity_informant.cgen`` and run the C against the reference.

``python tools/cgenplay.py FILE --org ORG --entry PC:NAME ... --volatile LO-HI
[--calls NAME:A*N,...] [--proof] [--playroutine-iterator] [-o DIR]``: the command line of
:func:`deity_informant.cgen.harness.translate_and_replay`, with the ``.c``'s metrics
(``tools/cmetrics.py``) and the translation's timings. The init's start states
(deity_informant_evidence's ``provenance.starts``) and, with ``--proof``, the other entries'
certified run facts
(deity_informant_evidence's ``runfacts.certify``, their union) are made here and given to the
harness.
"""

import argparse
import functools
import sys
from pathlib import Path

import cmetrics
from deity_informant_evidence import facts, provenance, runfacts
from deity_informant.cgen import Translation, harness, inventory
from deity_informant.smc.metrics import recovery
from deity_informant.cgen.__main__ import add_iterator_option, addr_range


def start(  # pylint: disable=too-many-arguments
    image, entries, volatile, calls, init, proof, *, length=None
):
    """``(states, facts)``: the start states ``init`` leaves for the one value of ``A`` the
    ``calls`` give it (none without ``init``) and, with ``proof``, the union of the other
    entries' run facts certified from them (else from ``image``), for ``length`` calls of each
    (deity_informant_evidence's ``certify(calls=)``; None: every call); None without ``proof``."""
    pcs = {name: pc for pc, name in entries}
    states = ()
    if init:
        inits = sorted({a for name, a in calls if name == init})
        if len(inits) > 1:
            raise ValueError(f"one init argument per replay: init is called with {inits}")
        states = provenance.starts(image, pcs[init], volatile, inits or None)
    if not proof:
        return states, None
    memories = [s.memory for s in states] or [bytes(image)]
    played = [pc for pc, name in entries if name != init]
    kw = {} if length is None else {"calls": length}
    return states, functools.reduce(
        facts.union, (runfacts.certify(memories, pc, volatile, **kw) for pc in played)
    )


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
    add_iterator_option(ap)
    ap.add_argument("--init", help="NAME of the entry called once, first")
    ap.add_argument(
        "--length", type=int, help="with --proof, facts of this many calls only (length mode)"
    )
    ap.add_argument("-o", "--out", default=".", help="directory for the .c, .h and library")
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
        calls = harness.parse_calls(args.calls, {name for _, name in entries})
        states, proof = start(
            image, entries, args.volatile, calls, args.init, args.proof, length=args.length
        )
        with inventory.collect():
            r = harness.translate_and_replay(
                image,
                entries,
                args.volatile,
                calls,
                out / Path(args.file).stem,
                sensitive=args.sensitive,
                translation=Translation(
                    loaded=args.loaded or (args.org, args.org + len(body)),
                    states=states,
                    proof=proof,
                    prologue=args.init,
                    iterator=args.iterator,
                ),
            )
    except ValueError as e:
        raise SystemExit(str(e)) from e
    info = r.info
    print(cmetrics.table([str(r.path)]))
    print(f"\n.c bytes {len(r.c)}, .h bytes {len(r.h)}, traps {len(info['traps'])}")
    operands = info["state"]["smc_operands"]
    print(f"unlifted SMC operand bytes {operands['unlifted']} {operands['bytes']}")
    jumps = {f"0x{pc:04X}": [f"0x{t:04X}" for t in ts] for pc, ts in sorted(info["jumps"].items())}
    traps = {k: (key[0], f"0x{key[1]:04X}") for k, key in sorted(info["traps"].items())}
    print(f"regions {len(info['regions'])}, jumps {jumps}, traps {traps}")
    print(f"structure {info['structure']}")
    print(f"recovery {recovery(info['inventory'])}")
    stages = ", ".join(f"{k} {v:.3f} s" for k, v in info["times"].items())
    print(f"translate {r.seconds:.3f} s ({stages})", flush=True)
    phases = ", ".join(f"{k} {v:.3f} s" for k, v in info["phase_times"].items())
    print(f"lift phases {phases}", flush=True)
    print(f"{r.calls} calls identical to the reference")
    return 0


if __name__ == "__main__":
    sys.exit(main())

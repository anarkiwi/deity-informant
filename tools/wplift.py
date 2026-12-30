"""Lift a program image whole and check the lift against the reference interpreter
(:func:`deity_informant.wholeprog.check`).

``python tools/wplift.py IMAGE --org 0x1000 --entry 0x1003 --calls 0x1003:0*3000
--volatile 0xC000-0xC100 [--init PC[:A]] [--facts F.json] [--save-facts F.json] [--dump OUT.txt]
[--cycles] [--check]``
"""

import argparse
import json
import sys
import time
from pathlib import Path

from deity_informant_evidence import trace
from deity_informant import wholeprog


def num(s):
    return int(s, 0)


def calls_spec(s):
    """``pc:a*n,...`` as ``[(pc, a)]`` in order."""
    out = []
    for part in s.split(","):
        head, _, n = part.partition("*")
        pc, _, a = head.partition(":")
        out += [(num(pc), num(a or "0"))] * num(n or "1")
    return out


def image_of(path, org):
    data = Path(path).read_bytes()
    if len(data) == 0x10000:
        return bytearray(data)
    img = bytearray(0x10000)
    img[org : org + len(data)] = data
    return img


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("image")
    ap.add_argument("--org", type=num, default=0)
    ap.add_argument("--entry", type=num, action="append", required=True)
    ap.add_argument("--calls", type=calls_spec, default=None)
    ap.add_argument("--volatile", action="append", default=[])
    ap.add_argument("--init", type=calls_spec, help="run PC[:A] on the reference first")
    ap.add_argument("--facts")
    ap.add_argument("--save-facts")
    ap.add_argument("--dump")
    ap.add_argument("--raw", action="store_true", help="skip optimization")
    ap.add_argument("--cycles", action="store_true", help="count cycles")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--backend", choices=("jit", "interp"), default="jit")
    args = ap.parse_args(argv)
    img = image_of(args.image, args.org)
    vol = [tuple(num(x) for x in v.split("-")) for v in args.volatile]
    for pc, a in args.init or ():
        wholeprog.reference_call(img, pc, a=a, volatile=vol)
    calls = args.calls or [(e, 0) for e in args.entry]
    if args.facts:
        facts = trace.Facts.loads(Path(args.facts).read_text(encoding="utf-8"))
    else:
        facts = trace.collect(
            img, lambda s: [s.call(pc, a) for pc, a in calls], progress=True, total=len(calls)
        )
    if args.save_facts:
        Path(args.save_facts).write_text(facts.dumps(), encoding="utf-8")
    t = time.perf_counter()
    prog = wholeprog.lift(
        img, args.entry, vol, facts, optimize=not args.raw, cycles=args.cycles, backend=args.backend
    )
    lift_ms = round(1e3 * (time.perf_counter() - t), 2)
    compile_s = prog.compile() if args.backend == "jit" else None
    compile_ms = None if compile_s is None else round(1e3 * compile_s, 2)
    print(json.dumps({"lift_ms": lift_ms, "compile_ms": compile_ms, **prog.stats}))
    if args.dump:
        Path(args.dump).write_text(str(prog), encoding="utf-8")
    if args.check:
        bad = wholeprog.check(img, prog, calls, vol)
        print(json.dumps({"exact": bad is None, "mismatch": bad, "deopts": prog.deopts}))
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

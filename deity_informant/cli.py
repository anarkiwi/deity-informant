"""Command-line interface for deity-informant.

Subcommands:
  disasm       linear-lift a code region and print mnemonics (illegals included)
  pcode        dump the raw P-Code op list for one instruction
  emit-sleigh  build the 6510 Ghidra/pypcode SLEIGH module (deity_informant.sleigh.build)
"""

from __future__ import annotations

import argparse
from importlib import import_module
from pathlib import Path

from deity_informant_6502.isa import ILLEGAL_OPCODES, lift

from .sleigh import build


def _disassembler():
    try:
        return import_module("dejennings")
    except ModuleNotFoundError as error:
        if error.name != "dejennings":
            raise
        raise SystemExit(
            "Install deity-informant[disasm] for the disasm and pcode commands"
        ) from error


def format_insn(mem, pc):
    """Return ``(length, text)`` for the instruction at ``pc`` (dejennings' text)."""
    op = mem[pc]
    length, text = _disassembler().insn_text(mem, pc)
    tag = "  ; illegal" if op in ILLEGAL_OPCODES else ""
    return length, "$%04X: %02X  %s%s" % (pc, op, text, tag)


def _load(path, org):
    data = Path(path).read_bytes()
    return _disassembler().Image().place(org, data).mem, len(data)


def cmd_disasm(args):
    mem, n = _load(args.file, args.org)
    pc = args.start if args.start is not None else args.org
    end = args.org + n
    if pc < args.org and end > 0x10000:
        pc += 0x10000
    if args.count:
        end = pc + args.count
    while pc < end:
        length, text = format_insn(mem, pc & 0xFFFF)
        print(text)
        pc += length
    return 0


def cmd_pcode(args):
    mem, _ = _load(args.file, args.org)
    rec = lift(mem, args.at)
    _, text = format_insn(mem, args.at)
    print(text)
    for mn, out, ins in rec["ops"]:
        o = "" if out is None else "%s = " % (out,)
        print("    %s%s %s" % (o, mn, ins))
    print("  len=%d cyc=%d pen=%s ctrl=%s" % (rec["len"], rec["cyc"], rec["pen"], rec["ctrl"]))
    return 0


def cmd_emit_sleigh(args):
    argv = ["--install", args.out] if args.out else []
    argv += ["--magic", args.magic] if args.magic else []
    for lo, hi in args.volatile:
        argv += ["--volatile", "0x%04X-0x%04X" % (lo, hi)]
    return build.main(argv)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="deity-informant",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    def org(p):
        p.add_argument("file")
        p.add_argument(
            "--org",
            type=lambda x: int(x, 0),
            default=0x1000,
            help="load address of FILE (default 0x1000)",
        )

    p = sub.add_parser("disasm", help="linear-lift a region and print mnemonics")
    org(p)
    p.add_argument("--start", type=lambda x: int(x, 0), default=None)
    p.add_argument("--count", type=int, default=0, help="bytes to disassemble (default whole file)")
    p.set_defaults(fn=cmd_disasm)

    p = sub.add_parser("pcode", help="dump raw P-Code for one instruction")
    org(p)
    p.add_argument("--at", type=lambda x: int(x, 0), required=True)
    p.set_defaults(fn=cmd_pcode)

    p = sub.add_parser("emit-sleigh", help="build the 6510 SLEIGH module")
    p.add_argument("-o", "--out", help="languages dir to install the built module into")
    p.add_argument("--magic", help="override the ANE/LXA magic constant, e.g. 0x00")
    p.add_argument(
        "--volatile",
        type=build.volatile_range,
        action="append",
        default=[],
        metavar="START-END",
        help="an inclusive address range whose reads must not fold (repeatable; default none)",
    )
    p.set_defaults(fn=cmd_emit_sleigh)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())

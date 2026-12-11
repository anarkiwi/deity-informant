"""Compile the 6510 SLEIGH module (stock 6502 legal set + our illegal .sinc).

Resolves the stock ``6502.slaspec`` from a Ghidra install (``$GHIDRA_INSTALL_DIR``)
or a pypcode install, copies it beside ``6510.slaspec`` (it is Ghidra's,
Apache-2.0, and deliberately not shipped here) in a work directory, then runs the
SLEIGH compiler there to emit ``6510.sla``. The package's ``languages/`` sources
are never written.

Usage:
    deity-informant emit-sleigh [-o DIR] [--magic 0xEE] [--volatile START-END ...]
    python -m deity_informant.sleigh.build [--sleigh PATH] [--magic M] [--out DIR] [--install DIR]
        [--volatile START-END ...]

``--out DIR`` keeps the work directory (default: a temporary one).

``--volatile START-END`` (repeatable, inclusive, none by default) marks an I/O range whose
reads and writes the decompiler must not fold, as a ``<volatile>`` range of ``6510.pspec``.

``--install DIR`` also copies the finished module (``6510.*`` + ``6510.sla``)
into ``DIR`` so Ghidra or pypcode can discover the ``6510:LE:16:default``
language (e.g. ``$GHIDRA_INSTALL_DIR/Ghidra/Processors/6510/data/languages`` or
``<pypcode>/processors/6510/data/languages``).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .smc import CONTEXT, patch_base, smc_sinc

LANGDIR = Path(__file__).resolve().parent / "languages"

SOURCES = (
    "6510.slaspec",
    "6510_alu.sinc",
    "6510_illegal.sinc",
    "6510.ldefs",
    "6510.pspec",
    "6510.cspec",
)
GENERATED = ("6502.slaspec", "6510_context.sinc", "6510_smc.sinc")


def find_base_slaspec() -> Path:
    """Locate the stock 6502.slaspec from a Ghidra or pypcode install."""
    ghidra = os.environ.get("GHIDRA_INSTALL_DIR")
    if ghidra:
        p = Path(ghidra) / "Ghidra/Processors/6502/data/languages/6502.slaspec"
        if p.is_file():
            return p
    try:
        import pypcode  # pylint: disable=import-outside-toplevel

        p = Path(pypcode.__file__).parent / "processors/6502/data/languages/6502.slaspec"
        if p.is_file():
            return p
    except ImportError:
        pass
    raise SystemExit(
        "cannot find stock 6502.slaspec: set GHIDRA_INSTALL_DIR or `pip install pypcode`"
    )


def find_sleigh() -> str:
    """Locate the SLEIGH compiler (Ghidra's or pypcode's bundled binary)."""
    ghidra = os.environ.get("GHIDRA_INSTALL_DIR")
    if ghidra:
        p = Path(ghidra) / "support/sleigh"
        if p.is_file():
            return str(p)
    try:
        import pypcode  # pylint: disable=import-outside-toplevel

        p = Path(pypcode.__file__).parent / "bin/sleigh"
        if p.is_file():
            return str(p)
    except ImportError:
        pass
    found = shutil.which("sleigh")
    if found:
        return found
    raise SystemExit("cannot find the SLEIGH compiler: set GHIDRA_INSTALL_DIR")


def volatile_range(text):
    """``(start, end)`` of ``START-END`` (inclusive, any base ``int`` accepts)."""
    try:
        lo, hi = (int(x, 0) for x in text.split("-"))
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not START-END: {text!r}") from e
    if not 0 <= lo <= hi <= 0xFFFF:
        raise argparse.ArgumentTypeError(f"not a range of the address space: {text!r}")
    return lo, hi


def volatile_pspec(text, ranges):
    """The processor spec ``text`` with a ``<volatile>`` element holding ``ranges``."""
    if not ranges:
        return text
    rows = "".join(
        f'    <range space="RAM" first="0x{lo:04x}" last="0x{hi:04x}"/>\n' for lo, hi in ranges
    )
    block = (
        '  <volatile outputop="write_volatile" inputop="read_volatile">\n'
        f"{rows}  </volatile>\n\n"
    )
    anchor = "  <default_memory_blocks>"
    return text.replace(anchor, block + anchor, 1)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sleigh", help="path to the SLEIGH compiler")
    ap.add_argument("--magic", help="override the ANE/LXA magic constant, e.g. 0x00")
    ap.add_argument("--out", help="build in this directory and keep it")
    ap.add_argument("--install", help="also copy the built module into this languages dir")
    ap.add_argument(
        "--volatile",
        type=volatile_range,
        action="append",
        default=[],
        metavar="START-END",
        help="an inclusive address range whose reads must not fold (repeatable; default none)",
    )
    args = ap.parse_args(argv)
    if args.out:
        return build(Path(args.out), args)
    with tempfile.TemporaryDirectory() as work:
        return build(Path(work), args)


def build(work, args):
    """Compile the module in ``work``; install it into ``args.install`` if given."""
    base = find_base_slaspec()
    sleigh = args.sleigh or find_sleigh()
    work.mkdir(parents=True, exist_ok=True)
    for name in SOURCES:
        shutil.copy(LANGDIR / name, work / name)
    pspec = work / "6510.pspec"
    pspec.write_text(volatile_pspec(pspec.read_text(), getattr(args, "volatile", [])))
    # generated build artifacts; SLEIGH wants context defined before constructors
    (work / "6502.slaspec").write_text(patch_base(base.read_text()))
    (work / "6510_context.sinc").write_text(CONTEXT)
    (work / "6510_smc.sinc").write_text(smc_sinc((LANGDIR / "6510_illegal.sinc").read_text()))

    cmd = [sleigh]
    if args.magic:
        cmd.append(f"-D MAGIC={args.magic}")
    cmd += ["6510.slaspec", "6510.sla"]
    print("compiling:", " ".join(cmd))
    r = subprocess.run(cmd, cwd=work, capture_output=True, text=True, check=False)
    errs = [ln for ln in (r.stdout + r.stderr).splitlines() if "ERROR" in ln]
    if r.returncode != 0 or errs:
        sys.stderr.write("\n".join(errs) or (r.stdout + r.stderr))
        raise SystemExit(f"\nSLEIGH compile failed (exit {r.returncode})")
    sla = work / "6510.sla"
    print(f"built {sla} ({sla.stat().st_size} bytes)")

    if args.install:
        dst = Path(args.install)
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("6510.sla", "6510.ldefs", "6510.pspec", "6510.cspec"):
            shutil.copy(work / name, dst / name)
        # Ghidra (unlike pypcode) compiles the .slaspec at load time and validates
        # the .sla against it, so the SLEIGH sources must be installed too -- ours
        # plus the stock 6502 @include sources. Copy .slaspec/.sinc only, never the
        # stock .ldefs (that would register a duplicate 6502 language).
        for src in list(base.parent.glob("*.slaspec")) + list(base.parent.glob("*.sinc")):
            shutil.copy(src, dst / src.name)
        for name in tuple(n for n in SOURCES if n.endswith((".slaspec", ".sinc"))) + GENERATED:
            shutil.copy(work / name, dst / name)
        # Ghidra discovers a Processor module only via a Module.manifest at the
        # module root (`.../<name>/data/languages` -> root is two levels up); without
        # it analyzeHeadless reports "Unsupported language". pypcode ignores it.
        if dst.parts[-2:] == ("data", "languages"):
            (dst.parents[1] / "Module.manifest").touch()
        print(f"installed 6510:LE:16:default into {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

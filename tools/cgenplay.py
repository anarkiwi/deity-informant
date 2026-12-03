"""Translate a program with ``deity_informant.cgen`` and play the C against the reference.

``python tools/cgenplay.py FILE (--psid | --org ORG --entry PC:NAME ...) --volatile LO-HI
[--calls NAME:A*N,...] [--overrun zero|last] [--proof] [-o DIR]`` compiles the ``.c`` with
``tools/cgenplay.c`` and checks each call's volatile writes (and reads of ``--sensitive``
addresses) against the reference; with ``--overrun zero`` or ``last`` the reference plays the
translation's rule (:class:`Overruns`); with ``--proof`` the entries' run facts are certified
from the start states and the translation lifts what they show ran.
"""

import argparse
import ctypes
import subprocess
import sys
import time
from pathlib import Path

from pysidtracker.image import SidImage
from tqdm import tqdm

import cmetrics
import startfacts
from cplay import fresh
from deity_informant import cgen, wholeprog
from deity_informant.cgen.__main__ import addr_range
from deity_informant.lifter import lift
from deity_informant.vm import PcodeVM, run_sub

HARNESS = Path(__file__).with_name("cgenplay.c")
CFLAGS = ("-std=c99", "-DCGEN_OOB_EXACT", "-O2", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC")


def build(src, out, flags=CFLAGS):
    """Compile the generated ``src`` (a path, or a list of translation units) with the
    harness to a new shared library named after ``out`` (:func:`cplay.fresh`); the loaded
    library."""
    out = fresh(out)
    srcs = [str(x) for x in (src if isinstance(src, list) else [src])]
    subprocess.run(["gcc", *flags, "-o", str(out), *srcs, str(HARNESS)], check=True)
    return ctypes.CDLL(str(out))


#: The status byte the host passes each entry: the flags clear, as :func:`entry_regs` has them.
ENTRY_P = 0


def entry_regs(a):
    """The register file an entry starts from: ``A``, ``SP`` $FF before the return address."""
    reg = [0] * 16
    reg[0], reg[3] = a, 0xFF
    return reg


class Overruns(PcodeVM):
    """The reference with the overrun rule of ``overruns`` (``info["overruns"]``): a data
    access by one of their instructions (not the pointer fetch of ``(zp),Y`` or ``(zp,X)``) at
    an address of its ``addr`` hull outside its ``ok`` runs writes nothing and reads 0, or with
    ``last`` (per run the first byte of its last entry and its size) the same byte of the last
    entry of the run below it (the first run's when none is). Each access of the ``volatile``
    ranges is logged as ``(addr, value, written)``."""

    __slots__ = ("at", "rules", "io", "log", "fetch")

    def __init__(self, image, overruns, volatile):
        super().__init__(image)
        self.volatile, self.at, self.log, self.fetch = False, None, [], 0
        self.rules = {o["pc"]: (o["addr"], o["ok"], o.get("last")) for o in overruns}
        self.io = volatile

    def skipped(self, a):
        """Whether the current instruction's access of ``a`` is skipped."""
        rule = self.rules.get(self.at)
        if self.fetch:
            self.fetch -= 1
            return False
        if rule is None or not rule[0][0] <= a <= rule[0][1]:
            return False
        return not any(lo <= a <= hi for lo, hi in rule[1])

    def instead(self, a):
        """The byte a skipped read of ``a`` reads by the current instruction's rule."""
        _, ok, last = self.rules[self.at]
        if not last:
            return 0
        i = max([k for k, (_, hi) in enumerate(ok) if hi < a] or [0])
        first, size = last[i]
        return self.mem[first + (a - first) % size]

    def _rd(self, addr, sz):
        val = 0
        for i in range(sz):
            a = (addr + i) & 0xFFFF
            b = self.instead(a) if self.skipped(a) else self.mem[a]
            if any(lo <= a < hi for lo, hi in self.io):
                self.log.append((a, b, 0))
            val |= b << (8 * i)
        return val

    def _wr(self, addr, val, sz):
        for i in range(sz):
            a, b = (addr + i) & 0xFFFF, (val >> (8 * i)) & 0xFF
            if not self.skipped(a):
                self.mem[a] = b
            if any(lo <= a < hi for lo, hi in self.io):
                self.log.append((a, b, 1))

    def step(self, pc, cache, lifter):
        self.at = pc
        self.fetch = 2 if self.mem[pc] & 0x0D == 0x01 else 0
        return super().step(pc, cache, lifter)

    def call(self, pc, a):
        """The log of a call of ``pc`` with ``A`` = ``a`` and ``SP`` $FF."""
        self.reg = entry_regs(a)
        self.log = []
        run_sub(self, pc, {}, lift)
        return self.log


def replay(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    lib,
    image,
    pcs,
    calls,
    volatile,
    sensitive=(),
    progress=False,
    trap=None,
    overruns=None,
    noarg=(),
    status=(),
):
    """Play ``calls`` ``[(name, a)]`` of the library on its own memory and the reference at
    ``pcs[name]`` from ``image``; AssertionError at the first call whose log differs. With
    ``trap`` ``(n, k)`` call ``n`` traps with ``k`` and the replay ends there; with
    ``overruns`` (``info["overruns"]``) the reference is :class:`Overruns`; the entries
    ``noarg`` take no argument in C (a replayed init), the reference's ``A`` still ``a``, and
    those of ``status`` (``info["status"]``) the status byte too, :data:`ENTRY_P`."""
    ctypes.memmove(ctypes.addressof(ctypes.c_uint8.in_dll(lib, "IO")), bytes(image), 0x10000)
    logn = ctypes.c_uint32.in_dll(lib, "logn")
    loga = (ctypes.c_uint16 * (1 << 20)).in_dll(lib, "loga")
    logv = (ctypes.c_uint8 * (1 << 20)).in_dll(lib, "logv")
    logw = (ctypes.c_uint8 * (1 << 20)).in_dll(lib, "logw")
    sens = (ctypes.c_uint16 * 64).in_dll(lib, "sensitive")
    for i, a in enumerate(sensitive):
        sens[i] = a
    ctypes.c_int.in_dll(lib, "nsensitive").value = len(sensitive)
    lib.call.argtypes = [ctypes.c_void_p, ctypes.c_uint8]
    lib.call2.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8]
    lib.call0.argtypes = [ctypes.c_void_p]
    fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name in pcs}
    ref = bytearray(image)
    zero = None if overruns is None else Overruns(image, overruns, volatile)
    keep = set(sensitive)
    for n, (name, a) in enumerate(tqdm(calls, disable=not progress, desc="calls", unit="call")):
        logn.value = 0
        if name in noarg:
            k = lib.call0(fns[name])
        elif name in status:
            k = lib.call2(fns[name], a, ENTRY_P)
        else:
            k = lib.call(fns[name], a)
        if trap is not None and n == trap[0]:
            assert k == trap[1], (n, name, "trap", k, "want", trap[1])
            return n
        got = [(loga[i], logv[i], logw[i]) for i in range(logn.value)]
        if zero is None:
            r = wholeprog.reference_call(
                ref, pcs[name], a=a, reg=entry_regs(a), volatile=volatile, log=True
            )
            log = [(addr, v, w) for addr, v, _c, w in r["log"]]
        else:
            log = zero.call(pcs[name], a)
        want = [(addr, v, int(w)) for addr, v, w in log if w or addr in keep]
        assert k < 0, (n, name, "trap", k)
        i = next((i for i, (g, w) in enumerate(zip(got, want)) if g != w), None)
        i = min(len(got), len(want)) if i is None and got != want else i
        assert i is None, (n, name, i, got[i : i + 4], want[i : i + 4])
    return len(calls)


def psid(data):
    """``(load, init, play, start song, body)`` of a PSID/RSID file."""
    tune = SidImage.from_sid(data)
    h = tune.header
    return tune.load, h.init_address, h.play_address, h.start_song, tune.image


def parse_calls(text, entries):
    """``NAME:A*N,...`` as ``[(name, a)]``; an entry name alone is called with ``A`` = 0."""
    out = []
    for item in filter(None, text.split(",")):
        name, _, rest = item.partition(":")
        a, _, n = (rest or "0").partition("*")
        assert name in entries, name
        out += [(name, int(a, 0))] * int(n or 1)
    return out


def main(argv=None):  # pylint: disable=too-many-locals
    """Command line: translate, compile, replay and report."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file")
    ap.add_argument("--psid", action="store_true", help="FILE is a PSID: init and play")
    ap.add_argument("--org", type=lambda s: int(s, 0), help="load address of a raw FILE")
    ap.add_argument(
        "--loaded", type=addr_range, help="LO-HI (HI exclusive): the program's bytes in a raw FILE"
    )
    ap.add_argument("--entry", action="append", default=[], help="PC:NAME")
    ap.add_argument(
        "--volatile", action="append", type=addr_range, default=[], help="LO-HI (HI exclusive)"
    )
    ap.add_argument("--sensitive", action="append", default=[], type=lambda s: int(s, 0))
    ap.add_argument("--calls", default="", help="NAME:A*N,... (default init then 3000 plays)")
    ap.add_argument("--init", help="NAME of the entry called once, first (--psid: init)")
    ap.add_argument("-n", type=int, default=3000, help="play calls after init with --psid")
    ap.add_argument("-o", "--out", default=".", help="directory for the .c, .h and library")
    ap.add_argument(
        "--overrun", choices=("trap", "zero", "last"), default="trap", help="cgen overrun"
    )
    ap.add_argument(
        "--proof", action="store_true", help="certify the entries' run facts and lift with them"
    )
    args = ap.parse_args(argv)
    data = Path(args.file).read_bytes()
    if args.psid:
        load, init, play, start, body = psid(data)
        entries = [(init, "init"), (play, "play")]
        calls = args.calls or f"init:{max(start - 1, 0)},play:0*{args.n}"
        args.init = args.init or "init"
    else:
        load, body = args.org, data
        entries = [(int(pc, 0), name) for pc, name in (e.split(":") for e in args.entry)]
        calls = args.calls
    image = bytearray(0x10000)
    image[load : load + len(body)] = body
    vol = args.volatile
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / Path(args.file).stem
    loaded = args.loaded or (load, load + len(body))
    pcs = {name: pc for pc, name in entries}
    plan = parse_calls(calls, pcs)
    sung = sorted({a for name, a in plan if name == args.init})
    if len(sung) > 1:
        raise SystemExit(f"one song per replay: init is called with {sung}")
    t = time.perf_counter()
    played, states = entries, ()
    if args.init:
        played = [(pc, n) for pc, n in entries if n != args.init]
        states = startfacts.starts(image, pcs[args.init], vol, sung or None)
    proof = None
    if args.proof:
        proof, _ = startfacts.proven(image, [pc for pc, _ in played], vol, states=states or None)
    c, h, info = cgen.translate(
        image,
        played,
        vol,
        args.sensitive,
        loaded=loaded,
        header=stem.with_suffix(".h").name,
        states=states,
        prologue=args.init,
        overrun=args.overrun,
        proof=proof,
    )
    wall = time.perf_counter() - t
    stem.with_suffix(".c").write_text(c, encoding="utf-8")
    stem.with_suffix(".h").write_text(h, encoding="utf-8")
    print(cmetrics.table([str(stem.with_suffix(".c"))]))
    print(f"\n.c bytes {len(c)}, .h bytes {len(h)}, regions {len(info['regions'])}")
    jumps = {f"0x{pc:04X}": [f"0x{t:04X}" for t in ts] for pc, ts in sorted(info["jumps"].items())}
    traps = {k: (key[0], f"0x{key[1]:04X}") for k, key in sorted(info["traps"].items())}
    print(f"jumps from the code {jumps}; traps {traps}")
    print(f"structure {info['structure']}")
    stages = ", ".join(f"{k} {v:.3f} s" for k, v in info["times"].items())
    print(f"translate {wall:.3f} s ({stages})", flush=True)
    phases = ", ".join(f"{k} {v:.3f} s" for k, v in info["phase_times"].items())
    print(f"lift phases: {phases}", flush=True)
    lib = build(stem.with_suffix(".c"), stem.with_suffix(".so"))
    zero = info["overruns"] if args.overrun != "trap" else None
    noarg = {args.init} if args.init else set()
    n = replay(
        lib,
        image,
        pcs,
        plan,
        vol,
        args.sensitive,
        True,
        overruns=zero,
        noarg=noarg,
        status=info["status"],
    )
    print(f"{n} calls identical to the reference")
    return 0


if __name__ == "__main__":
    sys.exit(main())

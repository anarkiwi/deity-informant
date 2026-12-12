"""The C host harness: compile a translation with ``harness.c`` and replay calls of its
entries against the reference interpreter (``docs/cgen.md``, *Validation*).

:func:`build` makes a shared library of the ``.c``, :func:`replay` checks each call's volatile
writes (and reads of sensitive addresses) against :func:`deity_informant.wholeprog.reference_call`
or :class:`Overruns`, and :func:`translate_and_replay` runs a program through both.
"""

import ctypes
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from tqdm import tqdm

from .. import runfacts, wholeprog
from ..masks import within
from . import translate
from ..lifter import lift
from ..vm import PcodeVM, run_sub

__all__ = [
    "CFLAGS",
    "ENTRY_P",
    "HARNESS",
    "Overruns",
    "Replayed",
    "build",
    "entry_regs",
    "fresh",
    "parse_calls",
    "replay",
    "translate_and_replay",
]


def fresh(out):
    """A new file named after ``out`` in its directory: the dynamic loader hands back the
    library it already loaded from a path, whatever the file there holds now."""
    out = Path(out)
    fd, path = tempfile.mkstemp(prefix=f"{out.stem}-", suffix=out.suffix, dir=out.parent)
    os.close(fd)
    return Path(path)


#: The host harness each build links: the I/O array, the access log and the entry calls.
HARNESS = Path(__file__).with_name("harness.c")
#: The compiler flags of :func:`build`.
CFLAGS = ("-std=c99", "-DCGEN_OOB_EXACT", "-O2", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC")


def build(src, out, flags=CFLAGS):
    """Compile the generated ``src`` (a path, or a list of translation units) with the
    harness to a new shared library named after ``out`` (:func:`fresh`); the loaded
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
        self.at, self.log, self.fetch = None, [], 0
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
            if within(a, self.io):
                self.log.append((a, b, 0))
            val |= b << (8 * i)
        return val

    def _wr(self, addr, val, sz):
        for i in range(sz):
            a, b = (addr + i) & 0xFFFF, (val >> (8 * i)) & 0xFF
            if not self.skipped(a):
                self.mem[a] = b
            if within(a, self.io):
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
    """Make ``calls`` ``[(name, a)]`` of the library on its own memory and the reference at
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


def parse_calls(text, entries):
    """``NAME:A*N,...`` as ``[(name, a)]``; an entry name alone is called with ``A`` = 0."""
    out = []
    for item in filter(None, text.split(",")):
        name, _, rest = item.partition(":")
        a, _, n = (rest or "0").partition("*")
        assert name in entries, name
        out += [(name, int(a, 0))] * int(n or 1)
    return out


@dataclass
class Replayed:
    """What :func:`translate_and_replay` made: the ``.c``, ``.h`` and ``info`` of the
    translation, their paths, the seconds it took and the calls that replayed identically."""

    c: str
    h: str
    info: dict
    path: Path
    seconds: float
    calls: int


def rules(info, overrun):
    """The overrun sites of ``info`` the reference applies: every one under the zero or last
    rule, under the trap rule those of the proven table extents (``extent``), None if none."""
    if overrun != "trap":
        return info["overruns"]
    return [o for o in info["overruns"] if o.get("extent")] or None


def translate_and_replay(  # pylint: disable=too-many-arguments,too-many-locals
    image,
    entries,
    volatile,
    calls,
    out,
    *,
    init=None,
    sensitive=(),
    loaded=None,
    overrun="trap",
    proof=False,
    devices=None,
    progress=True,
):
    """Translate the 64 KiB ``image``'s ``entries`` ``[(pc, name)]``, write ``out.c`` and
    ``out.h``, build them with the harness and replay ``calls`` ``[(name, a)]``: the
    :class:`Replayed`, AssertionError at the first call that differs. ``init`` names the
    prologue entry: it is run on the machine for the one value of ``A`` the calls give it and
    replayed, not translated; with ``proof`` the other entries' run facts are certified from
    its start states. ``devices`` is the device model, as :func:`translate` takes it."""
    out = Path(out)
    pcs = {name: pc for pc, name in entries}
    inits = sorted({a for name, a in calls if name == init})
    if len(inits) > 1:
        raise ValueError(f"one init argument per replay: init is called with {inits}")
    t = time.perf_counter()
    played, states = list(entries), ()
    if init:
        played = [(pc, n) for pc, n in entries if n != init]
        states = runfacts.starts(image, pcs[init], volatile, inits or None)
    facts = None
    if proof:
        facts, _ = runfacts.proven(image, [pc for pc, _ in played], volatile, states=states or None)
    c, h, info = translate(
        image,
        played,
        volatile,
        sensitive,
        loaded=loaded,
        header=out.with_suffix(".h").name,
        states=states,
        prologue=init,
        overrun=overrun,
        proof=facts,
        devices=devices,
    )
    seconds = time.perf_counter() - t
    out.with_suffix(".c").write_text(c, encoding="utf-8")
    out.with_suffix(".h").write_text(h, encoding="utf-8")
    lib = build(out.with_suffix(".c"), out.with_suffix(".so"))
    n = replay(
        lib,
        image,
        pcs,
        calls,
        volatile,
        sensitive,
        progress,
        overruns=rules(info, overrun),
        noarg={init} if init else set(),
        status=info["status"],
    )
    return Replayed(c, h, info, out.with_suffix(".c"), seconds, n)

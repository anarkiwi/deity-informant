"""The C host harness: compile a translation with ``harness.c`` and replay calls of its
entries against the reference interpreter (``docs/cgen.md``, *Validation*).

:func:`build` makes a shared library of the ``.c``, :func:`replay` checks each call's volatile
writes (and reads of sensitive addresses) against :func:`deity_informant.wholeprog.reference_call`,
:func:`replay_answers` its writes and reads in order, each read answered
as the original's was, and :func:`translate_and_replay` runs a program through both.
"""

import _ctypes
import ctypes
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from deity_informant_6502.isa import lift
from deity_informant_6502.vm import PcodeVM, run_sub
from deity_informant_analysis.masks import within
from tqdm import tqdm

from .. import wholeprog
from . import Output, Translation, translate

__all__ = [
    "CFLAGS",
    "ENTRY_P",
    "HARNESS",
    "Answered",
    "Replayed",
    "build",
    "entry_regs",
    "fresh",
    "library",
    "parse_calls",
    "replay",
    "replay_answers",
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
CFLAGS = ("-std=c99", "-O2", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC")


def build(src, out, flags=CFLAGS):
    """Compile the generated ``src`` (a path, or a list of translation units) with the
    harness to a new shared library named after ``out`` (:func:`fresh`); the loaded
    library."""
    out = fresh(out)
    srcs = [str(x) for x in (src if isinstance(src, list) else [src])]
    subprocess.run(["gcc", *flags, "-o", str(out), *srcs, str(HARNESS)], check=True)
    return ctypes.CDLL(str(out))


@contextmanager
def library(src, out):
    """Keep a generated library mapped only while its functions and data are in use."""
    lib = build(src, out)
    try:
        yield lib
    finally:
        _ctypes.dlclose(lib._handle)  # pylint: disable=protected-access


#: The status byte the host passes each entry: the flags clear, as :func:`entry_regs` has them.
ENTRY_P = 0


def entry_regs(a):
    """The register file an entry starts from: ``A``, ``SP`` $FF before the return address."""
    reg = [0] * 16
    reg[0], reg[3] = a, 0xFF
    return reg


class Answered(PcodeVM):
    """Log volatile writes and reads of sensitive inputs supplied by the host."""

    __slots__ = ("io", "inputs", "answer", "log", "at", "dropped", "unsure")

    def __init__(self, image, volatile, inputs, answer, *, reads=None):
        super().__init__(image)
        self.io, self.inputs, self.answer = volatile, inputs, answer
        self.log = []
        self.at = None
        self.dropped = frozenset(reads["dropped"]) if reads else frozenset()
        self.unsure = frozenset(reads["unsure"]) if reads else frozenset()

    def step(self, pc, cache, lifter):
        self.at = pc
        return super().step(pc, cache, lifter)

    def read(self, a):
        if not within(a, self.inputs):
            return self.mem[a]
        assert self.at not in self.unsure, f"${self.at:04X}: a read dropped in places"
        b = self.answer(a) & 0xFF
        if self.at not in self.dropped:
            self.log.append((a, b, 0))
        return b

    def _rd(self, addr, sz):
        return sum(self.read((addr + i) & 0xFFFF) << (8 * i) for i in range(sz))

    def _wr(self, addr, val, sz):
        super()._wr(addr, val, sz)
        for i in range(sz):
            a = (addr + i) & 0xFFFF
            if within(a, self.io):
                self.log.append((a, self.mem[a], 1))

    def call(self, pc, a):
        """The log of a call with A set to a and SP set to $FF."""
        self.reg = entry_regs(a)
        self.log = []
        run_sub(self, pc, {}, lift)
        return self.log


def _bind(lib, image, sensitive):
    """Load ``image`` into the library's memory and name its sensitive addresses; its log
    arrays ``(logn, loga, logv, logw)``."""
    ctypes.memmove(ctypes.addressof(ctypes.c_uint8.in_dll(lib, "IO")), bytes(image), 0x10000)
    logs = (
        ctypes.c_uint32.in_dll(lib, "logn"),
        (ctypes.c_uint16 * (1 << 20)).in_dll(lib, "loga"),
        (ctypes.c_uint8 * (1 << 20)).in_dll(lib, "logv"),
        (ctypes.c_uint8 * (1 << 20)).in_dll(lib, "logw"),
    )
    sens = (ctypes.c_uint8 * 0x10000).in_dll(lib, "sensitive")
    ctypes.memset(sens, 0, ctypes.sizeof(sens))
    for address in sensitive:
        sens[address] = 1
    lib.call.argtypes = [ctypes.c_void_p, ctypes.c_uint8]
    lib.call2.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8]
    lib.call0.argtypes = [ctypes.c_void_p]
    return logs


def _made(
    lib, fns, logs, call, noarg, status
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """``(k, log)``: the library's return code and access log of ``call`` ``(name, a)``."""
    logn, loga, logv, logw = logs
    name, a = call
    logn.value = 0
    if name in noarg:
        k = lib.call0(fns[name])
    elif name in status:
        k = lib.call2(fns[name], a, ENTRY_P)
    else:
        k = lib.call(fns[name], a)
    return k, [(loga[i], logv[i], logw[i]) for i in range(logn.value)]


def _wanted(log, keep):
    """The entries of a reference ``log`` a call's C log holds: writes, reads of ``keep``."""
    return [(addr, v, int(w)) for addr, v, w in log if w or addr in keep]


def _same(got, want, *call):
    """AssertionError naming ``call`` where its two logs first differ."""
    i = next((i for i, (g, w) in enumerate(zip(got, want)) if g != w), None)
    i = min(len(got), len(want)) if i is None and got != want else i
    assert i is None, (*call, i, got[i : i + 4], want[i : i + 4])


def replay(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    lib,
    image,
    pcs,
    calls,
    volatile,
    sensitive=(),
    progress=False,
    trap=None,
    noarg=(),
    status=(),
    bank=None,
    observe=None,
):
    """Make ``calls`` ``[(name, a)]`` of the library on its own memory and the reference at
    ``pcs[name]`` from ``image``; AssertionError at the first call whose log differs. With
    ``trap`` ``(n, k)`` call ``n`` traps with ``k`` and the replay ends there; the entries
    ``noarg`` take no argument in C (a replayed init), the reference's ``A`` still ``a``, and
    those of ``status`` (``info["status"]``) the status byte too, :data:`ENTRY_P`. ``bank``: the
    bank map the reference sees memory through (:func:`.wholeprog.reference_call`).
    With ``observe``, trace instructions and call ``observe(n, ref, result, got)`` at
    every matching boundary. The reference memory is borrowed for this call only."""
    logs = _bind(lib, image, sensitive)
    fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name in pcs}
    ref, dev = bytearray(image), bytearray(image)
    keep = set(sensitive)
    for n, (name, a) in enumerate(tqdm(calls, disable=not progress, desc="calls", unit="call")):
        k, got = _made(lib, fns, logs, (name, a), noarg, status)
        if trap is not None and n == trap[0]:
            assert k == trap[1], (n, name, "trap", k, "want", trap[1])
            return n
        r = wholeprog.reference_call(
            ref,
            pcs[name],
            a=a,
            reg=entry_regs(a),
            volatile=volatile,
            log=True,
            bank=bank,
            dev=dev,
            trace=observe is not None,
        )
        log = [(addr, v, w) for addr, v, _c, w in r["log"]]
        want = _wanted(log, keep)
        assert k < 0, (n, name, "trap", k)
        _same(got, want, n, name)
        if observe is not None:
            observe(n, ref, r, got)
    return len(calls)


def replay_answers(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    lib, image, pcs, calls, volatile, inputs, answer, *, reads=None, status=(), progress=False
):
    """Make ``calls`` ``[(name, a)]`` of the original (:class:`Answered`) and of the library,
    whose reads of ``inputs`` answer in order what the original's did; the number of calls,
    AssertionError at the first whose reads and writes differ in address, value or order.
    Pass info["reads"] for inputs whose unused reads may be dropped."""
    logs = _bind(lib, image, ())
    spans = [a for lo, hi in inputs for a in range(lo, hi)]
    recorded = (ctypes.c_uint8 * 0x10000).in_dll(lib, "recorded")
    values = (ctypes.c_uint8 * (1 << 16)).in_dll(lib, "answerv")
    given, taken = (ctypes.c_uint32.in_dll(lib, name) for name in ("answern", "answered"))
    fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name in pcs}
    original = Answered(image, volatile, inputs, answer, reads=reads)
    for a in spans:
        recorded[a] = 1
    try:
        for n, (name, a) in enumerate(tqdm(calls, disable=not progress, desc="calls", unit="call")):
            want = original.call(pcs[name], a)
            fed = bytes(v for _, v, w in want if not w)
            assert len(fed) <= len(values), (n, name, "reads", len(fed))
            values[: len(fed)] = fed
            given.value, taken.value = len(fed), 0
            k, got = _made(lib, fns, logs, (name, a), (), status)
            assert k < 0, (n, name, "trap", k)
            _same(got, want, n, name)
    finally:
        for a in spans:
            recorded[a] = 0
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
class Replayed:  # pylint: disable=too-many-instance-attributes
    """What :func:`translate_and_replay` made: the ``.c``, ``.h`` and ``info`` of the
    translation, the source path, elapsed translation time and number of matching calls."""

    c: str
    h: str
    info: dict
    path: Path
    seconds: float
    calls: int


def translate_and_replay(
    image,
    entries,
    volatile,
    calls,
    out,
    *,
    translation=None,
    sensitive=(),
    progress=True,
):
    """Build one translation and compare every call with the reference interpreter.

    The entries include the optional prologue. Supply its start state and any certified
    run facts in the Translation. The C prologue takes no arguments.
    """
    inputs = translation or Translation()
    init = inputs.prologue
    out = Path(out)
    entries = list(entries)
    pcs = {name: pc for pc, name in entries}
    inits = sorted({a for name, a in calls if name == init})
    if len(inits) > 1:
        raise ValueError(f"one init argument per replay: init is called with {inits}")
    if init and not inputs.states:
        raise ValueError(f"init {init} needs the start states it leaves")
    t = time.perf_counter()
    played = [(pc, n) for pc, n in entries if n != init] if init else list(entries)
    c, h, info = translate(
        image,
        played,
        volatile,
        sensitive,
        translation=inputs,
        output=Output(header=out.with_suffix(".h").name),
    )
    seconds = time.perf_counter() - t
    out.with_suffix(".c").write_text(c, encoding="utf-8")
    out.with_suffix(".h").write_text(h, encoding="utf-8")
    with library(out.with_suffix(".c"), out.with_suffix(".so")) as lib:
        n = replay(
            lib,
            image,
            pcs,
            calls,
            volatile,
            sensitive,
            progress,
            noarg={init} if init else set(),
            status=info["status"],
        )
    return Replayed(c, h, info, out.with_suffix(".c"), seconds, n)

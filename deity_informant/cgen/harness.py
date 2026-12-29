"""The C host harness: compile a translation with ``harness.c`` and replay calls of its
entries against the reference interpreter (``docs/cgen.md``, *Validation*).

:func:`build` makes a shared library of the ``.c``, :func:`replay` checks each call's volatile
writes (and reads of sensitive addresses) against :func:`deity_informant.wholeprog.reference_call`
or :class:`Overruns`, :func:`replay_answers` its writes and reads in order, each read answered
as the original's was, and :func:`translate_and_replay` runs a program through both.
"""

import ctypes
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from cloudchaymber.isa import lift
from cloudchaymber.masks import within
from cloudchaymber.vm import PcodeVM, run_sub
from tqdm import tqdm

from .. import wholeprog
from . import translate

__all__ = [
    "CFLAGS",
    "ENTRY_P",
    "HARNESS",
    "Answered",
    "Attributed",
    "Overruns",
    "Replayed",
    "accepted",
    "attribute",
    "build",
    "differing",
    "entry_regs",
    "fresh",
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
    an address of its ``addr`` hull outside its ``ok`` runs writes nothing and reads 0. Only
    the rules of ``applied``
    (instructions; None: every one) are made, the others' accesses as the machine makes them;
    ``hits`` holds per instruction of ``overruns`` the first call (counted from 0) in which it
    made such an access. Each access of the ``volatile`` ranges is logged as ``(addr, value,
    written)``."""

    __slots__ = ("at", "rules", "io", "log", "fetch", "applied", "hits", "calls")

    def __init__(self, image, overruns, volatile, applied=None):
        super().__init__(image)
        self.at, self.log, self.fetch, self.hits, self.calls = None, [], 0, {}, 0
        self.rules = {o["pc"]: (o["addr"], o["ok"]) for o in overruns}
        self.applied = set(self.rules) if applied is None else set(applied)
        self.io = volatile

    def skipped(self, a):
        """Whether the current instruction's access of ``a`` is skipped."""
        rule = self.rules.get(self.at)
        if self.fetch:
            self.fetch -= 1
            return False
        if rule is None or not rule[0][0] <= a <= rule[0][1]:
            return False
        if any(lo <= a <= hi for lo, hi in rule[1]):
            return False
        self.hits.setdefault(self.at, self.calls)
        return self.at in self.applied

    def read(self, a):
        """The byte the current instruction reads at ``a``, logged where volatile."""
        b = 0 if self.skipped(a) else self.mem[a]
        if within(a, self.io):
            self.log.append((a, b, 0))
        return b

    def _rd(self, addr, sz):
        return sum(self.read((addr + i) & 0xFFFF) << (8 * i) for i in range(sz))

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
        self.calls += 1
        return self.log


class Answered(Overruns):
    """The original with each read of the ``inputs`` ranges answered by ``answer(address)``;
    ``log`` holds those reads and every volatile write in order, but the reads of the
    instructions ``dropped`` (``info["reads"]["dropped"]``), which a translation does not
    make. A read of one of ``unsure`` is an AssertionError: whether the translation makes it
    is not known."""

    __slots__ = ("inputs", "answer", "dropped", "unsure")

    def __init__(self, image, volatile, inputs, answer, reads=None):
        super().__init__(image, (), volatile)
        reads = reads or {"dropped": (), "unsure": ()}
        self.inputs, self.answer = inputs, answer
        self.dropped, self.unsure = frozenset(reads["dropped"]), frozenset(reads["unsure"])

    def read(self, a):
        if not within(a, self.inputs):
            return self.mem[a]
        assert self.at not in self.unsure, f"${self.at:04X}: a read dropped in places"
        b = self.answer(a) & 0xFF
        if self.at not in self.dropped:
            self.log.append((a, b, 0))
        return b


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
    sens = (ctypes.c_uint16 * 64).in_dll(lib, "sensitive")
    for i, a in enumerate(sensitive):
        sens[i] = a
    ctypes.c_int.in_dll(lib, "nsensitive").value = len(sensitive)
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
):
    """Make ``calls`` ``[(name, a)]`` of the library on its own memory and the reference at
    ``pcs[name]`` from ``image``; AssertionError at the first call whose log differs. With
    ``trap`` ``(n, k)`` call ``n`` traps with ``k`` and the replay ends there; the entries
    ``noarg`` take no argument in C (a replayed init), the reference's ``A`` still ``a``, and
    those of ``status`` (``info["status"]``) the status byte too, :data:`ENTRY_P`. ``bank``: the
    bank map the reference sees memory through (:func:`.wholeprog.reference_call`)."""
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
        )
        log = [(addr, v, w) for addr, v, _c, w in r["log"]]
        want = _wanted(log, keep)
        assert k < 0, (n, name, "trap", k)
        _same(got, want, n, name)
    return len(calls)


def replay_answers(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    lib, image, pcs, calls, volatile, inputs, answer, reads=None, progress=False
):
    """Make ``calls`` ``[(name, a)]`` of the original (:class:`Answered`) and of the library,
    whose reads of ``inputs`` answer in order what the original's did; the number of calls,
    AssertionError at the first whose reads and writes differ in address, value or order.
    ``reads``: ``info["reads"]``."""
    logs = _bind(lib, image, ())
    spans = [a for lo, hi in inputs for a in range(lo, hi)]
    recorded = (ctypes.c_uint8 * 0x10000).in_dll(lib, "recorded")
    values = (ctypes.c_uint8 * (1 << 16)).in_dll(lib, "answerv")
    given, taken = (ctypes.c_uint32.in_dll(lib, name) for name in ("answern", "answered"))
    fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name in pcs}
    original = Answered(image, volatile, inputs, answer, reads)
    for a in spans:
        recorded[a] = 1
    try:
        for n, (name, a) in enumerate(tqdm(calls, disable=not progress, desc="calls", unit="call")):
            want = original.call(pcs[name], a)
            fed = bytes(v for _, v, w in want if not w)
            assert len(fed) <= len(values), (n, name, "reads", len(fed))
            values[: len(fed)] = fed
            given.value, taken.value = len(fed), 0
            k, got = _made(lib, fns, logs, (name, a), (), ())
            assert k < 0, (n, name, "trap", k)
            _same(got, want, n, name)
    finally:
        for a in spans:
            recorded[a] = 0
    return len(calls)


def differing(got, want):
    """The addresses whose accesses differ between two logs of one call: each address's
    values, in order, in ``got`` against ``want``."""
    per = ({}, {})
    for side, log in zip(per, (got, want)):
        for addr, v, w in log:
            side.setdefault((addr, w), []).append(v)
    return sorted(
        {
            addr
            for addr, w in per[0].keys() | per[1].keys()
            if per[0].get((addr, w)) != per[1].get((addr, w))
        }
    )


@dataclass
class Attributed:
    """What :func:`attribute` found: per accepted overrun site the first call in which the
    original made an access past its object (``hits``; the sites it never did are absent);
    the translation's differences from the original, ``[(call, addresses)]``; per difference
    ``(call, address)`` the sites whose rule alone makes it (``by_site``), and those only
    the rules together make, with the sites the original hit by then (``joint``)."""

    hits: dict
    differ: list
    by_site: dict
    joint: dict

    def report(self):
        """The attribution as JSON-ready data, addresses and sites by number."""
        return {
            "hits": {str(pc): n for pc, n in sorted(self.hits.items())},
            "differ": [[n, addrs] for n, addrs in self.differ],
            "by_site": {f"{n}:{a}": pcs for (n, a), pcs in sorted(self.by_site.items())},
            "joint": {f"{n}:{a}": pcs for (n, a), pcs in sorted(self.joint.items())},
        }


def attribute(  # pylint: disable=too-many-arguments,too-many-locals
    lib,
    image,
    pcs,
    calls,
    volatile,
    sites,
    *,
    sensitive=(),
    progress=False,
    noarg=(),
    status=(),
):
    """Replay ``calls`` of the library against the original, its differences each traced to
    an accepted overrun site of ``sites`` (``info["overruns"]``): the :class:`Attributed`.

    The original is the reference interpreter with no rule; the library must make what it
    makes with every rule of ``sites`` (AssertionError at the first call that differs, a
    difference no accepted site makes). Each difference from the original is attributed to
    the sites whose rule alone makes it, else to the rules together."""
    logs = _bind(lib, image, sensitive)
    fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name in pcs}
    keep = set(sensitive)
    original = Overruns(image, sites, volatile, applied=())
    full = Overruns(image, sites, volatile)
    orig, ruled = [], []
    for n, (name, a) in enumerate(tqdm(calls, disable=not progress, desc="calls", unit="call")):
        k, got = _made(lib, fns, logs, (name, a), noarg, status)
        assert k < 0, (n, name, "trap", k)
        want = _wanted(full.call(pcs[name], a), keep)
        _same(got, want, n, name)
        orig.append(_wanted(original.call(pcs[name], a), keep))
        ruled.append(want)
    differ = [(n, d) for n, (g, w) in enumerate(zip(ruled, orig)) if (d := differing(g, w))]
    alone = {}
    for pc in tqdm(sorted(original.hits), disable=not progress, desc="sites", unit="site"):
        one = Overruns(image, sites, volatile, applied={pc})
        for n, (name, a) in enumerate(calls):
            for addr in differing(_wanted(one.call(pcs[name], a), keep), orig[n]):
                alone.setdefault((n, addr), []).append(pc)
    by_site, joint = {}, {}
    for n, addrs in differ:
        for addr in addrs:
            if (n, addr) in alone:
                by_site[(n, addr)] = alone[(n, addr)]
            else:
                joint[(n, addr)] = sorted(pc for pc, m in original.hits.items() if m <= n)
    return Attributed(dict(original.hits), differ, by_site, joint)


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
    translation, their paths, the seconds it took, the calls that replayed identically (or
    with their differences from the original attributed, ``attributed``)."""

    c: str
    h: str
    info: dict
    path: Path
    seconds: float
    calls: int
    attributed: Attributed | None = None


def accepted(info):
    """The overrun sites of the proven table extents (``extent``) in ``info["overruns"]``: a
    store past a proven end is none (a read past it reads the table's overrun entries, as the
    original does)."""
    return [o for o in info["overruns"] if o.get("extent")]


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
    states=(),
    proof=None,
    devices=None,
    progress=True,
    storage="isolated",
):
    """Translate the address-space ``image``'s ``entries`` ``[(pc, name)]``, write ``out.c`` and
    ``out.h``, build them with the harness and replay ``calls`` ``[(name, a)]``: the
    :class:`Replayed`, AssertionError at the first call that differs. ``init`` names the
    prologue entry: it is run on the machine for the one value of ``A`` the calls give it and
    replayed, not translated, from ``states`` (awhbitahl's ``provenance.State`` it leaves, which
    the caller computes); ``proof`` is the other entries' run facts from them (awhbitahl's
    ``facts.Facts``, which the caller certifies), as :func:`translate` takes them; ``devices``
    is the device model, as :func:`translate` takes it. A
    translation with proven table extents' overrun sites (:func:`accepted`) is
    replayed against the original, each difference attributed to them (:func:`attribute`)."""
    out = Path(out)
    pcs = {name: pc for pc, name in entries}
    inits = sorted({a for name, a in calls if name == init})
    if len(inits) > 1:
        raise ValueError(f"one init argument per replay: init is called with {inits}")
    if init and not states:
        raise ValueError(f"init {init} needs the start states it leaves")
    t = time.perf_counter()
    played = [(pc, n) for pc, n in entries if n != init] if init else list(entries)
    c, h, info = translate(
        image,
        played,
        volatile,
        sensitive,
        loaded=loaded,
        header=out.with_suffix(".h").name,
        storage=storage,
        states=states,
        prologue=init,
        proof=proof,
        devices=devices,
    )
    seconds = time.perf_counter() - t
    out.with_suffix(".c").write_text(c, encoding="utf-8")
    out.with_suffix(".h").write_text(h, encoding="utf-8")
    lib = build(out.with_suffix(".c"), out.with_suffix(".so"))
    sites = accepted(info)
    if sites:
        got = attribute(
            lib,
            image,
            pcs,
            calls,
            volatile,
            sites,
            sensitive=sensitive,
            progress=progress,
            noarg={init} if init else set(),
            status=info["status"],
        )
        return Replayed(c, h, info, out.with_suffix(".c"), seconds, len(calls), got)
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

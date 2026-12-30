"""Whole-program lifting to optimized, executable P-Code (native; see ``docs/wholeprog.md``).

A ``Program`` holds functions of basic blocks of ops ``[mnemonic, out, [inputs], aux]`` with
varnodes ``[space, offset, size]``; ``Program.call`` executes it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace

import numpy as np
from deity_informant_evidence.trace import Facts
from tqdm import tqdm

from . import _native
from .devices import Model

_observer = ContextVar("analysis_observer", default=None)

__all__ = [
    "REGS",
    "Host",
    "Runs",
    "Options",
    "check",
    "entry_spec",
    "lift",
    "lift_many",
    "reference_call",
    "reference_calls",
]

#: Register-file indices of ``lift()`` registers by name.
REGS = {"a": 0, "x": 1, "y": 2, "sp": 3, "c": 8, "z": 9, "i": 10, "d": 11, "v": 13, "n": 14}


def _native_or_raise():
    if _native is None:  # pragma: no cover - sdist install
        raise ImportError("whole-program lifting needs the native extension")
    return _native


def entry_spec(e):
    """``pc`` or ``(pc, {register: values})`` as the native ``(pc, [(index, values)])``."""
    if isinstance(e, int):
        return (e, [])
    pc, regs = e
    return (pc, [(REGS[r] if isinstance(r, str) else r, sorted(v)) for r, v in regs.items()])


def _ranges(r):
    return [(int(lo), int(hi)) for lo, hi in r]


def _facts(f):
    if f is None:
        return None
    d = (f if isinstance(f, Facts) else Facts.from_dict(f)).to_dict()
    d.pop("ea", None)
    return d


BACKEND = "jit"
"""The default ``Program.backend`` of :func:`lift`: ``"jit"`` or ``"interp"``."""


@dataclass(frozen=True, kw_only=True)
class Runs:
    """Execution evidence, including the coverage of folded copies."""

    ran: Iterable[int] | None = None
    ran_edges: Iterable[tuple[int, int]] = ()
    unreachable: Iterable[tuple[int, int]] = ()
    ran_accesses: Iterable[tuple[int, bool, Iterable[int]]] = ()
    ran_data: Iterable[tuple[int, Iterable[int]]] = ()
    ran_states: Iterable[Iterable[tuple[int, bool, Iterable[int]]]] = ()
    ran_fetches: Mapping[int, Iterable[int]] | None = None
    guarded: Iterable[int] = ()
    fields: Iterable[tuple[int, int]] = ()
    unproven: Iterable[int] = ()
    proving: Iterable[int] = ()

    def lower(self):
        """Canonical integer and site order for the native solver."""
        return replace(
            self,
            ran=None if self.ran is None else sorted(map(int, self.ran)),
            ran_edges=sorted(_ranges(self.ran_edges)),
            unreachable=sorted(_ranges(self.unreachable)),
            ran_accesses=_values(self.ran_accesses),
            ran_data=_values(self.ran_data),
            ran_states=[_values(state) for state in self.ran_states],
            ran_fetches=_values(self.ran_fetches),
            guarded=sorted(set(map(int, self.guarded))),
            fields=sorted(_ranges(self.fields)),
            unproven=sorted(map(int, self.unproven)),
            proving=sorted(map(int, self.proving)),
        )


def _values(rows):
    """Lower address/value pairs and access-site triples in stable numeric order."""
    if isinstance(rows, Mapping):
        rows = rows.items()
    return sorted(
        (int(a), *map(bool, flags), sorted(map(int, values)))
        for a, *flags, values in (() if rows is None else rows)
    )


@dataclass(frozen=True, kw_only=True)
class Host:
    """Memory map, calling convention and initialization evidence."""

    bank: dict | None = None
    entry_sp: int | None = None
    loaded: tuple[int, int] | None = None
    free: Mapping[int, Iterable[int]] | None = None
    once: bool = False
    held: Iterable[int] = ()
    hold: bool = False
    devices: Model | None = None
    holds: Iterable[tuple[int, int]] = ()
    known: Mapping[int, Iterable[int]] | None = None
    driven: Mapping[int, Iterable[int]] | None = None
    started: bool = False

    def lower(self, volatile):
        """Keep the per-start order of free bytes and lower the device model."""
        return replace(
            self,
            free=sorted((int(a), list(map(int, v))) for a, v in (self.free or {}).items()),
            held=sorted(set(self.held)),
            devices=None if self.devices is None else self.devices.lower(volatile),
            holds=sorted(_ranges(self.holds)),
            known=_values(self.known),
            driven=None if self.driven is None else _values(self.driven),
        )


@dataclass(frozen=True, kw_only=True)
class Options:
    """Code generation and execution choices."""

    optimize: bool = True
    cycles: bool = False
    fold: bool = False
    sensitive: Iterable[int] | None = None
    checked: bool = False
    backend: str | None = None


def grouped(groups, options):
    """Bind flat keyword arguments for existing callers, rejecting ambiguous overrides."""
    for cls, value in groups:
        keys = {f.name for f in fields(cls)} & options.keys()
        if value is not None:
            if not isinstance(value, cls) or keys:
                raise TypeError(
                    f"expected one {cls.__name__} without separate fields {sorted(keys)}"
                )
            yield value
        else:
            yield cls(**{k: options.pop(k) for k in keys})
    if options:
        raise TypeError(f"unexpected keyword argument {min(options)!r}")


def lift(
    image,
    entries,
    volatile=(),
    facts=None,
    *,
    runs: Runs | None = None,
    host: Host | None = None,
    options: Options | None = None,
    _session=None,
    **legacy,
):
    """Lift ``entries`` of the program in ``image`` (the memory each entry starts from);
    ``cycles=True`` counts cycles and stamps volatile accesses with them; ``bank`` is a bank
    map (e.g. ``smc.machines.banked_map()``) memory is seen through; ``backend`` (default
    :data:`BACKEND`) is the engine ``Program.call`` runs it on; ``entry_sp`` declares the SP
    every entry is called at (``docs/wholeprog.md``, *Stack extent*), ``loaded`` the
    ``(lo, hi)`` the program was loaded to (*Table extents*), ``fold=True`` lifts copies of
    one routine as one function of the copy's index (*Instances*) and ``sensitive`` lists the
    volatile addresses whose reads have effects (a throw-away read reaching none is not made).
    ``free`` ``{addr: values}`` are the variables an init the host ran on ``image`` left: bytes
    of unknown value, ``values`` theirs on each of its runs, in order (``docs/cgen.md``,
    *Init*); ``once=True`` runs each entry once from ``image``
    (a host's init): a store into code makes cells only of the instructions that may run after
    it in the same call, and needs no code check (``docs/wholeprog.md``, *Init*); ``held`` the
    bytes such an init stored that hold one value on every run, the image's; ``hold=True``
    holds besides every byte of ``free`` of one value on every run that no store of the lift
    may write, and both bytes of a pointer pair or neither (``known`` and ``driven``, where
    given, its other bytes of one value; ``Program.held`` those it holds); ``devices`` a
    :class:`deity_informant.devices.Model` of what the volatile addresses answer; ``holds``
    ``[(lo, hi)]`` runs past the program the host holds as data besides those the lift's
    stores write (another lift's stores: part of the data block); ``checked=True`` that the
    host checks the entries' declared ``A``, ``X`` and ``Y`` values before each call (the
    analysis takes them, no entry guard tests them); ``known`` ``{addr: values}`` every
    value a byte of ``free`` may hold after the init, which that init's lift bounds it to
    (*Init*); ``driven``
    ``{addr: values}``, where the host calls the entries in a loop after such an init, what
    the init leaves whatever the data (``Program.exit`` of its lift): every entry starts
    from the driver head (*Driver loop*); ``started=True`` that the entries are lifted
    from given start states, apart from the prologue that left them: with run facts the
    accesses that stay in the data block are plain accesses into it (*Certified accesses*);
    ``ran`` the
    instruction starts the run facts show ran, any other lifted as a deopt (kind ``unrun``;
    None: every reached instruction lifted), ``ran_edges`` ``[(from, to)]`` the transfers
    they record, a branch arm none records a deopt of the same kind unless ``unreachable``
    ``[(from, to)]`` holds it (deity_informant_evidence synth's sides the code alone rules out):
    its branch
    goes to the other arm; and ``ran_accesses``
    ``[(pc, store, addresses)]`` the addresses each access site reached, its proven bound;
    ``ran_data`` ``[(pc, addresses)]`` those the data access of a load through a pointer took,
    where the facts tell it from the pointer's bytes;
    ``ran_states`` those each start state's own runs reached, a state per value of ``free``'s
    (one in none of them any state's runs may reach),
    and ``ran_fetches`` ``{addr: values}`` the values the runs fetched of the code bytes their
    stores patch;
    ``guarded`` the store instructions the translation makes only inside their table objects
    (see ``extents.md``): no load reads a value forwarded from one, only memory;
    ``fields`` ``[(addr, field)]`` the field of each byte of the fields the translation decides
    from layout: copies whose cells lie in different fields are not folded (*Instances*);
    ``unproven`` the instructions left out of ``ran`` that are taken to have run where a class of
    copies pairs them with one of ``proving``."""
    runs, host, options = grouped(((Runs, runs), (Host, host), (Options, options)), legacy)
    if options.sensitive is not None:
        options = replace(options, sensitive=sorted(set(options.sensitive)))
    ranges = _ranges(volatile)
    params = (
        bytes(image),
        [entry_spec(e) for e in entries],
        ranges,
        _facts(facts),
        runs.lower(),
        host.lower(ranges),
        options,
    )
    lift_program = _native_or_raise().lift_program
    reuse = {} if _session is None else {"session": _session}
    if (observe := _observer.get()) is None:
        prog = lift_program(*params, **reuse)
    else:
        names = ("image", "entries", "volatile", "facts", "runs", "host", "options")
        observe("native-input", dict(zip(names, params, strict=True)))
        prog = lift_program(*params, capture=True, **reuse)
        observe("discovery", prog.discovery)
        observe("native", prog)
    prog.backend = options.backend or BACKEND
    return prog


def lift_many(jobs, progress=True, optimize=True, cycles=False):
    """Lift ``[(image, entries, volatile, facts)]`` in parallel with a progress bar."""
    n = _native_or_raise()
    progs = n.lift_many(
        [
            (bytes(img), [entry_spec(e) for e in ents], _ranges(vol), _facts(f))
            for img, ents, vol, f in jobs
        ],
        progress,
        optimize,
        cycles,
    )
    for p in progs:
        p.backend = BACKEND
    return progs


def reference_call(mem, pc, **kw):
    """``run_to_rts`` on the reference interpreter with ``Program.call``'s bus; ``bank`` sees
    memory through a bank map, its devices' bytes kept in ``dev``; ``reads`` replays its
    volatile reads as ``Program.call``."""
    return _reference("reference_call", mem, pc, **kw)


def reference_calls(mem, pc, n, **kw):
    """``n`` :func:`reference_call` s of ``pc`` with A 0, each from the registers the last
    left (the first from ``reg``), ``port`` (when given) stored to $01 before each:
    ``(calls, cycles, halt)``, stopping after the first that does not return."""
    return _reference("reference_calls", mem, pc, n, **kw)


def _reference(name, *args, **kw):
    """The native reference interpreter's ``name`` of ``args``, ``volatile`` normalised."""
    if "volatile" in kw:
        kw["volatile"] = _ranges(kw["volatile"])
    return getattr(_native_or_raise(), name)(*args, **kw)


def phase_times():
    """``{phase: seconds}`` of the native lift's phases since the last call, summed over their
    runs (a phase run on several threads sums each thread's time)."""
    return {name: secs for name, secs, _ in _native_or_raise().phase_times()}


def check(img, prog, calls, volatile, progress=True):
    """Run ``calls`` ``[(pc, a)]`` from ``img`` on the reference and the lift ``prog``; the
    first mismatch ``(call, what, ...)`` or None. Without cycle counting a call the reference
    does not return from ends the check: the lift must stop with the same halt
    (``no-return``), at a later instruction boundary."""
    entries = prog.entries
    m1, m2 = bytearray(img), bytearray(img)
    s1 = s2 = {"reg": None, "cycles": 0}
    keys = ("log", "reg", "pc", "halt") + (("cycles",) if prog.cycles else ())
    for n, (pc, a) in enumerate(tqdm(calls, desc="check", unit="call", disable=not progress)):
        kw = {"log": True, "synth": True}
        r = reference_call(m1, pc, a=a, volatile=volatile, clocked=prog.cycles, **kw, **s1)
        o = prog.call(m2, entries.index(pc), a=a, **kw, **s2)
        if r["halt"] != "return" and not prog.cycles:
            return (n, "no-return") if o["halt"] == r["halt"] else (n, "halt", r["halt"], o["halt"])
        for k in keys:
            if r[k] != o[k]:
                return n, k, r[k] if k == "reg" else None, o[k] if k == "reg" else None
        diff = np.frombuffer(m1, np.uint8) != np.frombuffer(m2, np.uint8)
        diff[0x100 : 0x101 + r["reg"][3]] = False
        if diff.any():
            return n, "memory@%04x" % int(np.argmax(diff))
        s1 = {"reg": list(r["reg"]), "cycles": r["cycles"]}
        s2 = {"reg": list(o["reg"]), "cycles": o["cycles"] if prog.cycles else r["cycles"]}
    return None

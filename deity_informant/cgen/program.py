"""The static lift of a program as a :class:`Program`: the native lift along the certified runs,
DI memory adapter's table layout of them, and the synthetic runs' paths joined."""

from __future__ import annotations

import collections
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Callable

import numpy as np
from deity_informant_6502.call_layout import ENCODING
from deity_informant_6502.isa import addressing, pointer_bytes
from deity_informant_analysis import frontier, masks, ranges
from deity_informant_analysis.flow.graph import STOPS
from deity_informant_evidence import facts as certified
from deity_informant_evidence import synth
from deity_informant_evidence.provenance import gather
from deity_informant_evidence.trace import Facts
from deity_informant_memory.cells import cells as decide_cells
from deity_informant_memory.extents import NONE as NO_TABLES
from deity_informant_memory.extents import Layout

from .. import underlay, wholeprog
from ..memory_adapter import extents as table_extents
from . import access, emit, portable_inventory
from . import traps as trapinfo
from .regions import code_bytes

_JMP, _JSR = ENCODING["JMP", "abs"], ENCODING["JSR", "abs"]


#: Opcodes leaving through a computed target: ``JMP (ind)``, ``RTS``, ``RTI``, ``BRK``, the JAMs.
_EXIT = STOPS - {_JMP}


def jump_facts(facts, image):
    """The computed-jump edges of ``facts``: those leaving an exit (``JMP (ind)``, ``RTS``,
    ``RTI``, ``BRK``) and those of ``JMP``/``JSR`` going elsewhere than their operand, as
    ``Facts``."""
    f = facts if isinstance(facts, Facts) else Facts.from_dict(facts)
    edges = {
        (src, dst)
        for src, dst in f.edges
        if image[src] in _EXIT
        or image[src] in (_JMP, _JSR)
        and dst != image[(src + 1) & 0xFFFF] | image[(src + 2) & 0xFFFF] << 8
    }
    return Facts(edges=sorted(edges))


def run_evidence(facts, given, paths):
    """The jump facts ``facts`` (or None) with what the run facts show of the code itself: the
    opcodes the runs of ``paths`` fetch at an instruction they store over (``writes``), and
    the stack heights the runs of ``given`` execute each at (``heights``)."""
    return Facts(
        edges=[] if facts is None else facts.edges,
        writes={a: v for a, v in (paths.fetches or {}).items() if a in paths.executed},
        heights=getattr(given, "heights", None) or {},
    )


@dataclass
class Program:  # pylint: disable=too-many-instance-attributes
    """What :func:`.rendering.render` prints: lifted functions (sorted by entry PC) and their
    machine."""

    funcs: list
    entries: list
    image: bytes
    starts: set
    volatile: list
    sensitive: tuple = ()
    loaded: tuple | None = None
    constant: frozenset | None = None
    jumps: dict | None = None
    sets: dict | None = None
    #: Per instruction start whose opcode is no constant byte, the opcodes lifted at it.
    opcodes: dict | None = None
    written: list = ()
    bounds: dict | None = None
    addr_sets: dict | None = None
    #: The accesses into the data block, ``{(pc, store): runs}`` (``Program.data``).
    data: dict | None = None
    #: Per ``(zp),Y`` access, the words its pointer may hold (``Program.ptr_sets``).
    ptr_sets: dict | None = None
    #: The instruction bytes of the code no run takes that no access takes
    #: (:func:`unrun_code`), with the facts.
    unrun: np.ndarray | None = None
    reach: dict | None = None
    proven: dict | None = None
    #: Per access of no one address its hull and its base's (``Program.bases``).
    bases: dict | None = None
    #: The song set's certified run facts the caller gave
    #: (:class:`deity_informant_evidence.facts.Facts`).
    proof: certified.Facts | None = None
    #: The facts the code's paths take: :attr:`proof` joined with the synthetic facts
    #: (``deity_informant_evidence.synth.join``), else :attr:`proof`.
    paths: certified.Facts | None = None
    #: The proven table extents (:func:`deity_informant.memory_adapter.extents.layout`), with them.
    extents: Layout | None = None
    #: Per indexed instruction the code's index range (:func:`.ranges.index_ranges`), a
    #: check of the run facts.
    ranges: dict | None = None
    #: The seconds :func:`lift` spent by part: ``tables`` (the layout), ``synthetic`` (a
    #: callable giving the synthetic facts) and ``native`` (the native lifts, ``lifts`` of them).
    times: dict | None = None
    lifts: int = 0
    #: ``[(pc, copy)]`` run only as another copy of its class ran (``Program.class_run``).
    class_run: list = ()
    #: ``[(entries, rule, nodes)]``: every set of copies the fold considered (``Program.classes``).
    classes: list = ()
    #: The synthetic facts the paths join (``deity_informant_evidence.synth.Synthesized``), if any.
    synthetic: object = None
    #: ``{(branch, target): why}`` of the branch sides the synthetic facts find unreachable
    #: (``deity_informant_evidence.synth.Synthesized.sides``), lifted as no deopt.
    unreachable: dict | None = None
    regs: dict | None = None
    bounded: dict | None = None
    init: tuple | None = None
    #: The bytes init leaves constant for the other entries (*Init*), ascending.
    fixed: np.ndarray | None = None
    #: The stores of the entries' lift (``"entries"``: :func:`traps.stores`).
    stores: dict | None = None
    #: The bytes init stores in some state it leaves, or a code state differs in.
    init_stored: np.ndarray | None = None
    #: The register named at an address (``retrochipmap.Model.names``), or None: none named.
    names: Callable | None = None
    #: The ``[(lo, hi)]`` ranges (``hi`` exclusive) the caller reads between calls.
    live: tuple = ()
    #: How the program uses RAM below its devices (:class:`.underlay.Below`), None: it does not.
    below: object = None
    banks: tuple = ()

    missing: tuple = ()
    widening: tuple = ()

    def unbounded(self):
        """``[(pc, "no set")]`` of the pointer accesses (``reach``) no address set bounds."""
        sets = {pc for pc, _ in self.addr_sets or {}} | {pc for pc, _ in self.data or {}}
        return list(self.missing) + [
            (pc, "no set")
            for pc, hull in sorted((self.reach or {}).items())
            if pc not in sets and hull[0] != hull[1]
        ]


def _reject(problems):
    if problems:
        raise ValueError("; ".join(f"instruction {pc:#06x}: {reason}" for pc, reason in problems))


def _ranked(progs):
    """The functions of the lifts ``progs`` sorted by entry PC, their ``CALL`` s renumbered,
    and the index of the lift each comes from."""
    items = [(fn, k, i) for k, prog in enumerate(progs) for i, fn in enumerate(prog.functions)]
    order = sorted(range(len(items)), key=lambda j: items[j][0]["pc"])
    remap = {items[j][1:]: n for n, j in enumerate(order)}
    funcs, origin = [], []
    for j in order:
        fn, k, _ = items[j]
        for op in (op for op in emit.ops(fn) if op[0] == "CALL"):
            op[3] = remap[(k, op[3])]
        funcs.append(fn)
        origin.append(k)
    return funcs, origin


#: The facts a lift gives the layout, as :class:`Program` holds them.
_FACTS = ("sets", "bounds", "regs", "reach", "proven", "bounded", "addr_sets", "bases", "data")


def _raw(src):
    """``{name: dict}`` of the :data:`_FACTS` of ``src``, a lift or a :class:`Program`."""
    return {k: dict(getattr(src, k) or {}) for k in _FACTS}


def layout_facts(src):
    """Normalize address ranges and register sets for SSA optimization."""
    fx = _raw(src)
    sets = {a: (min(v), max(v)) for a, v in fx.pop("sets").items() if v}
    fx["sets"] = {**fx.pop("bounds"), **sets}
    fx["regs"] = {pc: tuple(bytes(x) for x in r) for pc, r in fx["regs"].items()}
    return SimpleNamespace(**fx)


def _lift_session():
    """Keep equal solver requests across the field refinement of one program."""
    return wholeprog.native_or_raise().LiftSession()


def lift(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    image,
    entries,
    volatile,
    facts=None,
    loaded=None,
    sensitive=(),
    states=(),
    prologue=None,
    devices=None,
    proof=None,
    tables=None,
    synthetic=None,
    under=None,
    *,
    iterator=False,
    report_only=False,
):
    """Lift ``entries`` into a :class:`Program` and report its statistics.

    ``facts`` supplies computed-jump targets. ``loaded`` bounds the loaded image.
    ``sensitive`` preserves volatile reads, including discarded reads. ``devices``
    models their responses and ``under`` distinguishes device registers from RAM.

    Lift each supplied initialization state, defaulting to ``image``. Bytes written
    during initialization remain variable unless :func:`.wholeprog.lift` proves
    them constant. ``prologue`` names the function replaying volatile accesses.
    With ``iterator=True`` the driver loop joins the initial memory and the states
    left by successive entry calls. Without a start state the seed is unknown.

    ``proof`` combines certified facts across start states. ``tables`` supplies
    table extents. ``synthetic`` accepts a :class:`deity_informant_evidence.synth.Synthesized`
    or a function of the certified table layout. Its facts extend path coverage
    and identify unreachable branch sides.
    """
    if under is not None and proof is None:
        raise ValueError("run facts show what a bank port maps: it needs proof")
    if proof is None and tables not in (None, NO_TABLES):
        raise ValueError("declared tables are placed by run facts: they need proof")
    image, entries = bytes(image), list(entries)
    played, state, other = entries, None, None
    host = wholeprog.Host(entry_sp=emit.ENTRY_REGS[3], loaded=loaded, devices=devices)
    if states:
        state = gather(image, list(states), volatile)
        image, other = _together(state)
    free = None if other is None else other.values()
    # The bytes init leaves, past what the entries' stores write: data the host holds.
    holds = [] if other is None else _held(other)

    given = None if proof is None else _given(proof, image, state)
    images = [image] if state is None else [x.tobytes() for x in state.states]
    if given is not None and given.banks is not None:
        given = underlay.flat(given, images)
    found = None if given is None else underlay.below(images, given, under, volatile)
    if found is not None:
        if found.port is None and found.ram.any():
            raise underlay.Unmapped("the program uses RAM below a device: its proof has to map it")
        # What a volatile address answers is by the port: any byte, not the device's alone.
        host = replace(host, devices=None)

    spent = collections.Counter()

    def timed(part, f, *args):
        """``f(*args)``, its seconds added to ``part`` of ``spent`` and its call counted."""
        t = time.perf_counter()
        try:
            return f(*args)
        finally:
            spent[part] += time.perf_counter() - t
            spent[part, "calls"] += 1

    def entries_lift(paths, dead=(), guarded=(), fields=()):
        """The lift of the entries but init along ``paths``' runs (none: every reached
        instruction), the sides ``dead`` dropped, the bytes of one value no store writes held
        (``hold``), the stores ``guarded`` made only inside their objects, copies folded only
        where their cells lie in one of the ``fields``."""
        return wholeprog.lift(
            image,
            [q for q, _ in played],
            volatile,
            facts=facts if paths is None else run_evidence(facts, given, paths),
            _session=session,
            options=wholeprog.Options(fold=True, sensitive=sensitive),
            host=replace(
                host,
                free=free,
                hold=other is not None,
                holds=holds,
                started=other is not None,
                known=None if other is None else orbit_values(given, free, image),
                driven={} if iterator else None,
            ),
            runs=wholeprog.Runs(
                ran=None if paths is None else sorted(paths.executed - unproven),
                ran_edges=() if paths is None else sorted(paths.edges),
                unreachable=[k for k, _ in dead],
                ran_accesses=(
                    ()
                    if paths is None
                    else sorted((*k, sorted(at)) for k, at in paths.accesses.items())
                ),
                ran_data=() if paths is None else _pointed(paths),
                ran_states=_state_accesses(given) if paths is not None and given.states else (),
                ran_fetches=None if paths is None else paths.fetches,
                guarded=guarded,
                fields=fields,
                unproven=() if paths is None else paths.executed & unproven,
                proving=given.executed if unproven else (),
            ),
        )

    def layout_of(prog):
        """The table layout of the song set's facts over the index ranges of ``prog``'s code,
        None without proof or tables."""
        if given is None or tables == NO_TABLES:
            return None, None
        funcs, _ = _ranked([prog])
        query = ranges.of_lift(
            image,
            prog.starts,
            prog.code,
            prog.jumps,
            {**prog.sets, **prog.opcodes},
            funcs,
            [q for q, _ in played],
            volatile,
            # The generated C enters every entry with the decimal flag clear.
            decimal=False,
        )
        if observe is not None:
            observe("ranges", query)
        code = ranges.index_ranges(query)
        # The opcodes of code the start states differ in, which no store of the runs patches.
        ran, spans = underlay.memory(given, found, volatile)
        ran = replace(ran, fetches={**prog.opcodes, **(given.fetches or {})})
        args = (ran, images, [q for q, _ in played], spans, _register_names(devices), code)
        got = (
            table_extents.layout(*args) if tables is None else table_extents.declared(*args, tables)
        )
        if observe is not None:
            observe(
                "layout",
                {
                    "indices": code,
                    "evidence": ran,
                    "spans": spans,
                    "layout": got.json(),
                    "overruns": list(got.overruns()),
                    "of_site": got.of_site,
                },
            )
        return got, code

    observe = wholeprog.analysis_observer.get()
    session = (
        _lift_session() if given is not None and tables != NO_TABLES and synthetic is None else None
    )
    unproven = frozenset()
    prog = timed("native", entries_lift, given)
    layout, code = timed("tables", layout_of, prog)
    if callable(synthetic) and given is not None:
        synthetic = timed("synthetic", synthetic, layout)
    paths = given if given is None or synthetic is None else synth.join(given, synthetic)
    if paths is not given and paths.banks is not None:
        paths = underlay.flat(paths, images)
    dead = _unreachable(synthetic) if given is not None else ()
    guarded = () if layout is None else sorted({r.pc for r in layout.overruns() if r.store})
    fields = () if layout is None else _fields(layout)
    unproven = _unproven(given, synthetic, paths)
    ran = {} if state is None or paths is None else _only_run(prog, given, paths)
    if ran:
        state.states[:, list(ran)] = list(ran.values())
        image, other = _together(state)
        free, holds = other.values(), _held(other)
    if observe is not None:
        observe(
            "refinement",
            {
                "synthetic": synthetic if given is not None else None,
                "joined": paths is not given,
                "unproven": unproven,
                "dead": dead,
                "guarded": guarded,
                "fields": fields,
                "adjusted": ran,
            },
        )
    changed = paths is not given or guarded or ran
    if changed:
        session = None
    if changed or fields:
        prog = timed("native", entries_lift, paths, dead, guarded, fields)
    del session
    funcs, _ = _ranked([prog])
    fixed = frozenset(prog.held)
    starts = set(prog.starts)
    p = Program(funcs, played, image, starts, [tuple(v) for v in volatile])
    p.sensitive, p.loaded = tuple(sensitive), loaded
    p.constant, p.jumps, p.written = frozenset(prog.code), dict(prog.jumps), list(prog.written)
    vars(p).update(_raw(prog))
    p.ptr_sets = {pc: set(w) for pc, w in prog.ptr_sets.items()}
    p.opcodes = dict(prog.opcodes)
    p.class_run = list(prog.class_run)
    p.classes = list(prog.classes)
    p.synthetic = synthetic if given is not None else None
    p.times = {k: spent[k] for k in ("tables", "synthetic", "native") if spent[k, "calls"]}
    p.lifts = spent["native", "calls"]
    if state is not None:
        p.init, p.fixed = (prologue, state), np.array(sorted(fixed), dtype=np.int64)
        p.init_stored = other.mask
        p.written += holds
    if given is not None:
        p.proof, p.paths = given, paths
        p.unreachable = dict(dead)
        p.extents, p.ranges = layout, code
        p.below = underlay.below(images, paths, under, volatile, given)
        p.unrun = unrun_code(p)
        p.data = _without(p.data, p.unrun)
        missing = tuple(access.missing_accesses(image, given, p.opcodes))
        checks = list(
            access.check_bounds(access.AccessFacts(image, p.opcodes), paths, p.addr_sets, given)
        )
        p.widening = tuple((pc, reason) for pc, valid, reason in checks if valid)
        p.missing = missing + tuple((pc, reason) for pc, valid, reason in checks if not valid)
        if not report_only:
            _reject(p.unbounded())
    p.stores = {"entries": trapinfo.stores(prog)}

    p.names = None if devices is None else devices.names
    p.banks = portable_inventory.banks(devices)
    return p, prog.stats


def _register_names(devices):
    """The device register named at an address (its canonical one's), None without names."""
    if devices is None or devices.names is None:
        return None
    return lambda a: devices.names(devices.canon(a))


def prologue_name(p):
    """The name of ``p``'s function replaying a start state's volatile accesses, or None."""
    return None if p.init is None else p.init[0]


def _fields(layout):
    """``[(address, field)]``: each byte of each field DI memory adapter finds in the facts of
    ``layout`` (:func:`deity_informant_memory.cells.cells` over all bytes),
    and each scalar cell it decides, a field of its own, the fields numbered: the copies a
    lift folds keep their cells in one field, so copies whose cell is a scalar in one and
    no cell in another do not fold."""
    got = decide_cells(layout, np.ones(0x10000, dtype=bool))
    fams = [[(int(b) + d) & 0xFFFF for b in bases] for bases, fs in got.structs for d in fs]
    fams += [[int(a)] for a in got.scalars]
    return sorted((a, i) for i, fam in enumerate(fams) for a in fam)


def _unproven(given, synthetic, paths):
    """The store instructions only synthetic runs make (``synthetic``'s facts, none of the
    song set's facts ``given`` run) whose stores ``paths``, the joined facts, prove at no
    address (see ``synth.unproven``): each is lowered as unrun, so a path to it deopts
    and it stores no byte, but where the lift folds it as a copy of one the song set runs."""
    if synthetic is None or paths is given:
        return frozenset()
    return frozenset(
        pc
        for pc, store in synthetic.facts.accesses
        if store and not paths.accesses.get((pc, True)) and not given.ran(pc)
    )


def _unreachable(synthetic):
    """``[((branch, target), why)]`` of the sides ``synthetic`` (``Synthesized``) finds the code
    alone rules out, none without it."""
    if synthetic is None:
        return []
    return sorted(
        ((s.branch, s.target), s.why) for s in synthetic.sides if s.outcome == "unreachable"
    )


def _given(proof, image, state):
    """``proof``, the facts of the runs from each start state (each state init leaves,
    ``state``, else ``image``), as many as there are start states."""
    starts = [image] if state is None else state.states
    if proof.states and len(proof.states) != len(starts):
        raise ValueError(f"facts of {len(proof.states)} states for {len(starts)} start states")
    return proof


def _together(state):
    """``(image, starts)`` the start states ``state`` are lifted as: the first one's memory, and
    they with the bytes the others hold otherwise free, song data being no constant of the
    code either."""
    return state.states[0].tobytes(), state.with_states(state.states[1:])


def _held(starts):
    """The ``[lo, hi)`` runs of the bytes ``starts`` leave free."""
    return [(a, a + n) for a, n in masks.runs(starts.mask)]


def _only_run(prog, given, paths):
    """``{addr: value}``: the bytes the runs of ``given`` only execute where the start states
    differ in them (``prog.ran_code``), but for those the runs only ``paths`` holds take."""
    ran = prog.ran_code
    if not ran:
        return ran
    taken = {(pc + i) & 0xFFFF for pc in paths.executed - given.executed for i in range(3)}
    return {a: v for a, v in ran.items() if a not in taken.union(*paths.accesses.values())}


def _state_accesses(given):
    """Per value of a start state's byte the lift takes (``free``: every state's, then every
    one's but the first's again) the accesses of the state's own runs in the song set's facts
    ``given``."""
    each = [[(*k, at) for k, at in state.items()] for state in given.states]
    return each + each[1:]


def _pointed(paths):
    """``[(pc, addresses)]``: the data addresses of each load of ``paths`` through a pointer, its
    access after the pointer's two (:attr:`deity_informant_evidence.facts.Facts.slots`)."""
    return [(pc, at) for (pc, store, i), at in (paths.slots or {}).items() if i == 2 and not store]


def orbit_values(given, free, image):
    """``{addr: values}``: per byte of ``free`` the certified runs store (the song set's facts
    ``given``), every value it holds at any call over the runs: the facts' ``cells``;
    of a byte only fetched as an instruction byte, the values its fetches take (``fetches``);
    of a byte of a ``(zp),Y`` pointer pair, its byte of the pointers its loads read through
    (``bases``). A byte no run stores keeps its start value, as does one none of these
    bound."""
    if given is None or not free:
        return {}
    facts = given
    stored, loaded = set(), set()
    for (_, store), at in facts.accesses.items():
        (stored if store else loaded).update(at)
    out = {a: set(v) for a, v in (facts.cells or {}).items() if a in free and a in stored}
    for a, v in (facts.fetches or {}).items():
        if a in free and a in stored and a not in loaded:
            out.setdefault(a, set()).update(v)
    pairs, bases = {}, facts.bases or {}
    last = {}
    for pc, store, i in bases:
        if not store and addressing(image[pc]).indirect == "post":
            last[pc] = max(i, last.get(pc, i))
    for pc, i in last.items():
        got = bases[(pc, False, i)]
        q, high = pointer_bytes(image, pc)
        pairs.setdefault(q, set()).update(b & 0xFF for b, _ in got)
        pairs.setdefault(high, set()).update(b >> 8 for b, _ in got)
    for a, v in pairs.items():
        if a in free and a in stored and a not in out:
            out[a] = v
    return {a: sorted(v) for a, v in sorted(out.items())}


def code_facts(p):
    """The facts of ``p``'s code paths: the song set's joined with the synthetic ones, else
    the song set's."""
    got = getattr(p, "paths", None)
    return p.proof if got is None else got


def unrun_code(p):
    """The instruction bytes of the code no run of ``p``'s paths takes (deity_informant_6502's
    ``frontier``) that no access of them takes and the start states hold alike: code,
    constant, though never lifted."""
    paths = code_facts(p)
    sides = frontier.frontier(p.image, paths.executed, paths.edges, paths.fetches)
    got = code_bytes(p.image, {pc for s in sides for pc in s.unrun})
    got[[a for at in paths.accesses.values() for a in at]] = False
    if p.init is not None:
        states = p.init[1].states
        got[(states != states[:1]).any(axis=0)] = False
    return got


def _without(data, mask):
    """The data block runs ``{(pc, store): [(lo, hi)]}`` (``hi`` exclusive) of ``data`` less
    the bytes of ``mask``."""
    out = {}
    for k, rs in (data or {}).items():
        got = [(lo + s, lo + s + n) for lo, hi in rs for s, n in masks.runs(~mask[lo:hi])]
        if got:
            out[k] = got
    return out

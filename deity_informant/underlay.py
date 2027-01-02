"""RAM below memory-mapped devices: which of the two an instruction reaches (docs/underlay.md).

A bank port selects whether an address is a device's or the RAM below it. The runs of a program
give the port at each of their instructions, and its transfers carry it into code no run takes.
"""

from collections import defaultdict
from dataclasses import dataclass, field, replace

import numpy as np
from deity_informant_6502 import isa
from deity_informant_6502.call_layout import ENCODING, MAX_INSTRUCTION, STACK
from deity_informant_analysis import masks
from deity_informant_analysis.graph import Graph
from deity_informant_analysis.lattice import Bits
from deity_informant_analysis.solve import solve
from deity_informant_evidence import banked, runfacts

_PHP, _PLP = ENCODING["PHP", "impl"], ENCODING["PLP", "impl"]
_LDA, _STA, _JMP = ENCODING["LDA", "imm"], ENCODING["STA", "zp"], ENCODING["JMP", "abs"]
#: What the read-modify-writes add to the port.
_STEP = {"INC": 1, "DEC": -1}


class Unmapped(ValueError):
    """An access that no fact or test places in a device or in the RAM below it."""


@dataclass(frozen=True)
class Port:
    """A bank port: its value is ``(data | ~dir) & mask`` of its two cells, and the values
    ``io`` map the devices in."""

    io: frozenset
    dir: int = 0
    data: int = 1
    mask: int = 7

    def __post_init__(self):
        if self.mask & (self.mask + 1):
            raise ValueError("the port's bits are its lowest")

    def value(self, image):
        """The port's value in memory ``image``."""
        return (image[self.data] | ~image[self.dir]) & self.mask

    def values(self):
        """Every value the port may take."""
        return set(range(self.mask + 1))

    def machine(self, volatile=()):
        """The memory map deity_informant_evidence runs: the devices at ``volatile``, none for
        flat memory."""
        if (self.dir, self.data, self.mask) != (0, 1, 7):
            raise ValueError("deity_informant_evidence maps memory by a three-bit port at $00/$01")
        return banked.Map(io={(v, lo): hi - lo for v in self.io for lo, hi in volatile})


@dataclass(frozen=True)
class Under:
    """What tells a device from the RAM below it: the ``port``, its values ``{pc: values}`` where
    the program is entered (``entered``), and the facts of ``runs`` (:func:`runs`) showing it."""

    port: Port
    entered: dict = field(default_factory=dict)
    runs: tuple = ()


@dataclass(frozen=True)
class Below:
    """The accesses of a program that uses RAM below its devices: ``sees`` ``{pc: {bool}}``,
    whether they are mapped in there; ``ram`` the bytes reached as RAM (bool [65536]); ``stops``
    the instructions that hand code of the runs an unproven port; the ``port``, None where facts
    of flat memory leave its cells unproven."""

    sees: dict
    ram: np.ndarray
    stops: frozenset
    port: Port | None

    def space(self, pcs):
        """Which the instructions ``pcs``, copies of one, reach: ``"io"``, ``"ram"``,
        ``"either"`` by the port, or None where that is not proven."""
        seen = [self.sees.get(pc) for pc in pcs]
        if not seen or None in seen:
            return None
        both = frozenset().union(*seen)
        if len(both) == 2:
            return None if self.port is None else "either"
        return "io" if True in both else "ram"


def runs(images, entry, port, calls):
    """The run facts in flat memory of ``entry`` from each of ``images`` over ``calls`` (a count
    each, None: every call), each call entered with its image's port: what the port maps,
    exactly up to the first use of RAM below a device."""
    counts = calls or (None,) * len(images)
    return tuple(_run(image, entry, port, n) for image, n in zip(images, counts))


def _run(image, entry, port, calls):
    """One of :func:`runs`. An orbit carries the port from call to call, so an entry that stores
    to it is run again through code setting it, in bytes the first run leaves alone."""

    def orbit(state, pc):
        return banked.certify([state], pc, (), port.machine(), runfacts.LIMIT, calls)

    facts = orbit(image, entry)
    cells = {port.dir, port.data}
    if not any(w and at & cells for (_, w), at in facts.accesses.items()):
        return facts
    enter = [_PHP, _LDA, image[port.dir], _STA, port.dir, _LDA, image[port.data], _STA, port.data]
    enter = bytes([*enter, _LDA, 0, _PLP, _JMP, *entry.to_bytes(2, "little")])
    used = masks.mask(at=sorted(set().union(*facts.accesses.values())), size=65536)
    used[: STACK.stop] = True
    used[[pc + k & 0xFFFF for pc in facts.executed for k in range(MAX_INSTRUCTION)]] = True
    free = np.flatnonzero(~np.lib.stride_tricks.sliding_window_view(used, len(enter)).any(axis=1))
    if not free.size:
        raise runfacts.Unproven("no memory is free to set the port from")
    at = int(free[0])
    own = range(at, at + len(enter))
    facts = orbit(image[:at] + enter + image[own.stop :], at)
    return replace(facts, executed=facts.executed.difference(own))


def uses_ram(facts, port, volatile):
    """Whether one of ``facts`` (:func:`runs`) reaches a ``volatile`` address as RAM."""
    vol = masks.mask(volatile, size=65536)
    return any(
        value not in port.io and vol[list(at)].any()
        for one in facts
        for (_, _, value), at in one.bank_accesses.items()
    )


def certify(images, entry, volatile, port, calls):
    """The run facts of ``entry`` from each of ``images`` over ``calls`` with the devices at
    ``volatile`` where ``port`` maps them, else RAM; an entry has to set the port it is called
    with, and without ``calls`` to load no device."""
    kw = {} if calls is None else {"calls": list(calls)}
    return runfacts.certify(images, entry, (), machine=port.machine(volatile), **kw)


def flat(facts, images):
    """Mapped run ``facts`` from ``images`` with the ``slots``, ``bases``, ``cells`` and
    ``fetches`` of flat ones: each access's whatever the port, the values of memory loaded or
    stored and of code stored to, in no device. No byte is scratch."""
    slots, bases, cells = defaultdict(set), defaultdict(set), defaultdict(set)
    stored = set()
    for (pc, store, bank, slot, addr), values in facts.bank_values.items():
        slots[pc, store, slot].add(addr)
        if (bank, addr) not in facts.outputs:
            cells[addr] |= values
            if store:
                stored.add(addr)
    for (pc, store, _, slot, _), pairs in facts.bank_bases.items():
        bases[pc, store, slot] |= pairs
    fetches = {a: set(v) for a, v in facts.fetches.items() if a in stored}

    def started(held):
        return {a: tuple(sorted(v.union(m[a] for m in images))) for a, v in sorted(held.items())}

    return replace(
        facts,
        slots={k: frozenset(v) for k, v in sorted(slots.items())},
        bases={k: frozenset(v) for k, v in sorted(bases.items())},
        cells=started(cells),
        fetches=started(fetches),
        scratch=frozenset(),
    )


def _merged(facts, name):
    """The mapping ``name`` of each of ``facts`` together."""
    out = defaultdict(set)
    for one in facts:
        for key, held in getattr(one, name).items():
            out[key] |= held
    return out


def follow(images, facts, start, port, proof, fixed=True):
    """``({pc: values}, stops)``: the port at the instructions the transfers of ``facts`` reach
    from ``start`` (left as given where ``fixed``), by what each store to its cells may leave
    (``proof``: the run facts, which prove a cell's values); ``stops`` those that hand one of
    ``start`` a value it does not have."""
    writes = [(pc, at) for (pc, w), at in facts.accesses.items() if w]
    stores = set().union(*(at for _, at in writes))
    driven = port.dir not in stores and all(
        image[port.dir] & port.mask == port.mask for image in images
    )
    out = {}
    for pc, at in writes:
        if port.data in at and driven:
            out[pc] = _stored(images, facts, pc, port, stores, proof)
        elif at & {port.dir, port.data}:
            out[pc] = lambda _: port.values()
    after = defaultdict(list)
    for a, b in facts.edges:
        after[a].append(b)
    nodes = set(start).union(after, *(after.values()))
    graph = Graph(sorted(nodes), after, start)
    stops = set()

    def bits(values):
        return sum(1 << int(v) for v in set(values))

    initial = {pc: bits(values) for pc, values in start.items()}

    def transfer(pc, state):
        if pc in out:
            state = bits(v for value in Bits.members(state) for v in out[pc](value))
        return [(None, state)]

    def refine(pc, _tag, target, state, _before):
        if fixed and target in initial:
            if pc not in initial and state & ~initial[target]:
                stops.add(pc)
            return None
        return state

    result = solve(graph, Bits, transfer, initial, refine=refine)
    held = {pc: set(Bits.members(state)) for pc, state in result.IN.items()}
    return held, frozenset(stops)


def _stored(images, facts, pc, port, stores, proof):
    """What the store at ``pc`` to the data cell makes of the port's value before it, as a
    function to the set of values after: one more or less, the constant loaded before it, any a
    store of the runs of ``proof`` leaves there, or any at all."""
    held = (proof.cells or {}) if proof.ran(pc) else {}
    any_of = {v & port.mask for v in held.get(port.data, port.values())}
    before = [a for a, b in facts.edges if b == pc]
    fixed = stores.isdisjoint({pc, *before, *(a + 1 for a in before)})
    names = {isa.OPCODES[image[pc]][0] for image in images}
    name = names.pop() if len(names) == 1 and fixed else None
    if name in _STEP:
        return lambda v: {v + _STEP[name] & port.mask}
    load = ("LD" + name[2:], "imm") if name in ("STA", "STX", "STY") else None
    loads = {(isa.OPCODES[m[a]], m[a + 1] & port.mask) for m in images for a in before}
    if loads and all(op == load for op, _ in loads):
        any_of = {v for _, v in loads}
    return lambda _: any_of


def _uses(facts, sees, mapped, port, vol):
    """``[(key, addresses in ``vol``, whether as a device's)]`` of the accesses of ``facts``:
    by the port of the ``mapped`` accesses at the instructions those hold, else by what the
    port there ``sees``, None where that is not one."""
    ran, out = {pc for pc, _, _ in mapped}, []
    for (pc, w), at in facts.accesses.items():
        seen = sees.get(pc, ())
        if pc not in ran:
            out.append(((pc, w), {a for a in at if vol[a]}, *(seen if len(seen) == 1 else [None])))
    out += [
        ((pc, w), {a for a in at if vol[a]}, value in port.io)
        for (pc, w, value), at in mapped.items()
    ]
    return [x for x in out if x[1]]


def _sees(held, port):
    """``{pc: {bool}}``: whether the values ``held`` of ``port`` map the devices in."""
    return {pc: frozenset(v in port.io for v in values) for pc, values in held.items() if values}


def below(images, facts, under, volatile, proof=None):
    """The :class:`Below` of a program from the ``facts`` of its paths, of which its runs'
    (``proof``, None: the same) alone prove what they find; None where the devices are mapped in
    at every use of the ``volatile`` addresses."""
    if under is None:
        return None
    port, vol, proof = under.port, masks.mask(volatile, size=65536), proof or facts
    ran = [*under.runs, *([proof] if proof.banks is not None else [])]
    start, mapped = _merged(ran, "banks"), _merged(ran, "bank_accesses")
    for pc, values in under.entered.items():
        start[pc] |= set(values)
    held, stops = follow(images, facts, start, port, proof)
    sees = _sees(held, port)
    uses = _uses(facts, sees, mapped, port, vol)
    if stops:
        wide = _sees(follow(images, facts, start, port, proof, fixed=False)[0], port)
        if all(wide.get(pc) == sees.get(pc) for (pc, _), _, _ in uses):
            stops = frozenset()
    if all(device for _, _, device in uses) and not stops:
        return None
    shown = defaultdict(set)
    for (pc, _), _, device in uses:
        if device is not None:
            shown[pc].add(device)
    sees.update((pc, frozenset(devices)) for pc, devices in shown.items())
    ram = masks.mask(
        at=sorted(set().union(*(at for (pc, _), at, _ in uses if False in shown[pc]))), size=65536
    )
    return Below(sees, ram, stops, port if facts.banks is not None else None)


def memory(facts, found, volatile):
    """``(facts, volatile)`` of the program's memory alone, for a reader that tells a device by
    its address: the bytes ``found`` (:class:`Below`) has as RAM are not volatile, and an access
    of the device there is none."""
    if found is None or not found.ram.any():
        return facts, volatile

    def only(accesses):
        out = {}
        for key, at in (accesses or {}).items():
            if False not in found.sees.get(key[0], (False,)):
                at = frozenset(a for a in at if not found.ram[a])
            if at:
                out[key] = at
        return out

    left = masks.runs(masks.mask(volatile, size=65536) & ~found.ram)
    states = tuple(map(only, facts.states))
    facts = replace(facts, accesses=only(facts.accesses), slots=only(facts.slots), states=states)
    return facts, [(lo, lo + n) for lo, n in left]

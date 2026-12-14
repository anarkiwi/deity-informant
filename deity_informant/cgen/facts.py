"""Run facts a caller gives the C generator: each instruction's data accesses and the edges
between instructions over the runs it claims, checked against the code they name
(docs/certified.md)."""

from dataclasses import MISSING, dataclass, field, fields

import numpy as np
from cloudchaymber.isa import MODE_LEN, OPCODES, template
from jennings.isa import RMW_MNEMONICS
from jennings.opcodes import MEM_MODES

#: The flag register each conditional branch tests and the value it branches on.
BRANCHES = {
    OPCODES[op][0]: (["r", t.ctrl[1], 1], t.ctrl[2])
    for op in sorted(OPCODES)
    if (t := template(op)).ctrl[0] == "br"
}
#: Instructions that access the stack page whatever their operand.
STACK = frozenset({"PHA", "PHP", "PLA", "PLP", "JSR", "RTS", "RTI", "BRK"})
#: Instructions whose next instruction their bytes do not fix.
ANYWHERE = frozenset({"RTS", "RTI", "BRK"})


@dataclass(frozen=True)
class Facts:
    """The accesses, instructions and edges of the runs a caller claims.

    Attributes:
        accesses: ``{(pc, store): frozenset of addresses}`` of each instruction's data accesses.
        executed: the instructions that run.
        edges: ``(pc, next)`` of consecutive instructions within a call.
        proven: ``{entry pc: how}``: how the caller proved each entry's facts.
        certificates: JSON-ready records of the caller's proofs.
        states: per start state, in order, its own ``accesses``.
        assumed: what the caller's proof rests on.
        slots: ``{(pc, store, i): frozenset of addresses}`` of each access ``i`` of an
            instruction.
        bases: ``{(pc, store, i): frozenset of (base, index)}`` each access ``i`` was formed
            from: for ``(zp),Y`` the pointer word and ``Y``, for ``abs,X``/``abs,Y`` the
            operand and the register.
        state_slots: per start state, in order, its own ``slots``.
        state_bases: per start state, in order, its own ``bases``.
        cells: ``{addr: values}``, ascending, every value each data byte the runs store held
            (its start value included), of the bytes whose values the proof bounds.
        scratch: the bytes every run stores before it loads them.
        fetches: ``{addr: values}``, ascending, every value each instruction byte the runs
            store held when an instruction fetched it as its opcode or an operand, of the
            bytes whose values the proof bounds.
    """

    accesses: dict = field(default_factory=dict)
    executed: frozenset = frozenset()
    edges: frozenset = frozenset()
    proven: dict = field(default_factory=dict)
    certificates: tuple = ()
    states: tuple = ()
    assumed: tuple = ()
    slots: dict = field(default_factory=dict)
    bases: dict = field(default_factory=dict)
    state_slots: tuple = ()
    state_bases: tuple = ()
    cells: dict = field(default_factory=dict)
    scratch: frozenset = frozenset()
    fetches: dict = field(default_factory=dict)

    def __or__(self, other):
        return Facts(
            union(self.accesses, other.accesses),
            self.executed | other.executed,
            self.edges | other.edges,
            {**self.proven, **other.proven},
            self.certificates + other.certificates,
            per_state(self.states, other.states),
            tuple(dict.fromkeys(self.assumed + other.assumed)),
            union(self.slots, other.slots),
            union(self.bases, other.bases),
            per_state(self.state_slots, other.state_slots),
            per_state(self.state_bases, other.state_bases),
            _values(self, other, "cells"),
            frozenset(_scratch(self, other) | _scratch(other, self)),
            _values(self, other, "fetches"),
        )

    def __setstate__(self, state):
        """Unpickle ``state``, the fields a version that pickled it lacked at their defaults."""
        for f in fields(self):
            if f.name in state:
                value = state[f.name]
            elif f.default is not MISSING:
                value = f.default
            else:
                value = f.default_factory()
            object.__setattr__(self, f.name, value)

    def addresses(self, pcs):
        """The addresses the data accesses (loads and stores) of instructions ``pcs`` take."""
        out = set()
        for pc in pcs:
            out |= self.accesses.get((pc, False), frozenset())
            out |= self.accesses.get((pc, True), frozenset())
        return out

    def touches(self, a):
        """Whether a data access of the runs takes address ``a``."""
        return any(a in at for at in self.accesses.values())

    def reads(self, a, fetched=False):
        """Whether the runs may read byte ``a``: a data access takes it or, where ``fetched``,
        an instruction run may hold it."""
        held = fetched and any((a - k) & 0xFFFF in self.executed for k in range(3))
        return held or self.touches(a)

    def ran(self, pc):
        """Whether instruction ``pc`` runs."""
        return pc in self.executed

    def song_data(self, image):
        """The song data, ascending: the bytes the runs load, minus those they may store,
        minus the bytes of the instructions they execute (each opcode ``image`` or the runs'
        fetches give it)."""
        out = np.zeros(0x10000, dtype=bool)
        for (_, store), at in self.accesses.items():
            if not store and at:
                out[np.fromiter(at, np.int64)] = True
        for (_, store), at in self.accesses.items():
            if store and at:
                out[np.fromiter(at, np.int64)] = False
        for pc in self.executed:
            ops = self.fetches.get(pc, (image[pc],))
            n = max(MODE_LEN[OPCODES[op][1]] if op in OPCODES else 1 for op in ops)
            out[[(pc + k) & 0xFFFF for k in range(n)]] = False
        return np.flatnonzero(out)

    def summary(self):
        """JSON-ready counts and the caller's records, for ``info["certified"]``."""
        return {
            "entries": {f"{pc:04x}": how for pc, how in sorted(self.proven.items())},
            "executed": len(self.executed),
            "sites": len(self.accesses),
            "certificates": list(self.certificates),
            "assumed": list(self.assumed),
        }


def _scratch(a, b):
    """The scratch bytes of ``a`` that are scratch for ``b`` too: those ``b`` never accesses
    or holds scratch itself."""
    return {x for x in a.scratch if x in b.scratch or not b.touches(x)}


def _values(a, b, name):
    """The value sets ``name`` (``cells`` or ``fetches``) of facts ``a`` and ``b`` together:
    a byte one side bounds where the other bounds it too or never reads it (no data access
    takes it, for ``fetches`` no instruction run may hold it)."""
    x, y = getattr(a, name), getattr(b, name)
    out = {}
    for at in x.keys() | y.keys():
        if at in x and at in y:
            out[at] = tuple(sorted(set(x[at]) | set(y[at])))
        elif not (b if at in x else a).reads(at, name == "fetches"):
            out[at] = x.get(at, y.get(at))
    return out


def per_state(a, b):
    """Per-state facts ``a`` and ``b`` (tuples of ``{key: set}``) together: each state's
    joined where both give the same states, else the side that gives any."""
    if a and b and len(a) == len(b):
        return tuple(union(x, y) for x, y in zip(a, b))
    return a or b


def union(a, b):
    """The accesses ``a`` and ``b`` (``{key: addresses}``) together."""
    out = dict(a)
    for k, at in b.items():
        out[k] = out.get(k, frozenset()) | at
    return out


#: Instructions that write memory: stores, read-modify-writes and pushes.
WRITES = frozenset(
    {"STA", "STX", "STY", "SAX", "SHA", "SHX", "SHY", "TAS", "PHA", "PHP", "JSR", "BRK"}
    | {"ASL", "LSR", "ROL", "ROR", "INC", "DEC", "SLO", "RLA", "SRE", "RRA", "ISC", "DCP"}
)
#: Instructions outside the memory modes that read memory: pulls and returns.
PULLS = frozenset({"PLA", "PLP", "RTS", "RTI", "BRK"})


def _kinds():
    """Per opcode: its length, whether it may load (a memory mode's dummy reads included),
    whether it may store (0 length: undefined)."""
    n, ld, st = np.zeros(256, np.int64), np.zeros(256, bool), np.zeros(256, bool)
    for op, (mn, mode) in OPCODES.items():
        n[op] = MODE_LEN[mode]
        ld[op] = mode in MEM_MODES or mode == "ind" or mn in PULLS
        st[op] = mn in WRITES and (mode in MEM_MODES or mn in STACK)
    return n, ld, st


LEN, LOADS, STORES = _kinds()


class _Code:
    """The instructions of ``images`` (the start states), those at pcs whose bytes differ
    between them or that ``stored`` (a mask) may write being unknown."""

    def __init__(self, images, stored):
        mem = np.stack([np.frombuffer(bytes(m), np.uint8)[:0x10000] for m in images])
        self.mem = np.concatenate([mem[0], mem[0, :2]])
        moved = (mem != mem[:1]).any(axis=0) | stored
        self.moved = np.concatenate([[0], np.cumsum(np.concatenate([moved, moved[:2]]))])

    def known(self, pc):
        """Whether the bytes of the instruction at ``pc`` are its in every run."""
        n = max(int(LEN[self.mem[pc]]), 1)
        return self.moved[pc + n] == self.moved[pc]

    def decode(self, pc):
        """``(mnemonic, mode, length, operand)`` of the instruction at ``pc``."""
        op = int(self.mem[pc])
        mn, mode = OPCODES.get(op, ("???", "impl"))
        n = int(LEN[op])
        lo, hi = int(self.mem[pc + 1]), int(self.mem[pc + 2])
        return mn, mode, n, (lo | hi << 8) if n == 3 else lo


def _reaches(mn, mode, operand, a):
    """Whether instruction ``mn`` in ``mode`` with ``operand`` may access address ``a``."""
    if mn in STACK and 0x100 <= a < 0x200:
        return True
    if mode in ("zp", "abs"):
        return a == operand
    if mode in ("zpx", "zpy"):
        return a < 0x100
    if mode in ("absx", "absy"):
        return (a - (operand & 0xFF00)) & 0xFFFF <= (operand & 0xFF) + 0xFF
    if mode == "ind":
        return a in (operand, (operand & 0xFF00) | ((operand + 1) & 0xFF))
    return mode in ("indx", "indy") or (mn == "BRK" and a in (0xFFFE, 0xFFFF))


def _successors(mn, mode, n, operand, pc):
    """The instructions instruction ``pc`` may pass to, or None for any."""
    if mn in ANYWHERE or mode == "ind":
        return None
    if mn in ("JMP", "JSR"):
        return {operand}
    after = (pc + n) & 0xFFFF
    if mn in BRANCHES:
        return {after, (after + (operand ^ 0x80) - 0x80) & 0xFFFF}
    return {after}


def check(facts, images):
    """Raise ValueError naming the first fact of ``facts`` the code of ``images`` (the start
    states) contradicts: a site that never runs, or of an instruction that does not access
    memory so or there; an edge its instruction cannot take; overlapping instructions an edge
    does not reach both of."""
    stored = np.zeros(0x10000, bool)
    for (_, store), at in facts.accesses.items():
        if store:
            stored[list(at)] = True
    code = _Code(images, stored)
    for (pc, store), at in sorted(facts.accesses.items()):
        if pc not in facts.executed:
            raise ValueError(f"facts: an access at ${pc:04X} that never runs")
        if not code.known(pc):
            continue
        mn, mode, _, operand = code.decode(pc)
        if not (STORES if store else LOADS)[code.mem[pc]]:
            raise ValueError(f"facts: ${pc:04X} ({mn}) does not {'store' if store else 'load'}")
        bad = sorted(a for a in at if not _reaches(mn, mode, operand, a))
        if bad:
            raise ValueError(f"facts: ${pc:04X} ({mn} {mode}) cannot access ${bad[0]:04X}")
    for pc, nxt in sorted(facts.edges):
        if pc in facts.executed and code.known(pc):
            mn, mode, n, operand = code.decode(pc)
            succ = _successors(mn, mode, n, operand, pc)
            if succ is not None and nxt not in succ:
                raise ValueError(f"facts: ${pc:04X} ({mn}) cannot pass to ${nxt:04X}")
    reached = {b for _, b in facts.edges}
    _overlaps(code, np.array(sorted(facts.executed), np.int64), reached)
    _slots(facts, code)
    _values_check(facts, code, stored)


#: Modes whose data access is formed from an operand or pointer and an index.
INDEXED = frozenset({"absx", "absy", "zpx", "zpy", "indx", "indy"})


def _slots(facts, code):
    """Raise ValueError where a slot or base of ``facts`` contradicts the code: a slot whose
    addresses are not its instruction's accesses, past the accesses its instruction makes, or
    a base of an instruction that forms none or that does not form the slot's addresses."""
    for key, at in sorted(facts.slots.items()):
        pc, store, i = key
        if not at <= facts.accesses.get((pc, store), frozenset()):
            raise ValueError(f"facts: slot {i} of ${pc:04X} is not among its accesses")
        if code.known(pc) and i >= _placed(*code.decode(pc)[:2]):
            raise ValueError(f"facts: ${pc:04X} makes no access {i}")
    for key, pairs in sorted(facts.bases.items()):
        pc, store, i = key
        at = facts.slots.get(key)
        if at is None:
            raise ValueError(f"facts: a base of ${pc:04X} access {i} with no slot")
        if not code.known(pc):
            continue
        mn, mode, _, operand = code.decode(pc)
        if mode not in INDEXED:
            raise ValueError(f"facts: ${pc:04X} ({mn} {mode}) forms no base")
        for base, index in sorted(pairs):
            if _formed(mode, operand, base, index) not in at:
                raise ValueError(f"facts: ${pc:04X} base ${base:04X} and {index} form no slot")
    for name, joined in (("slots", facts.slots), ("bases", facts.bases)):
        per = getattr(facts, f"state_{name}")
        together = {}
        for own in per:
            together = union(together, own)
        if per and together != joined:
            raise ValueError(f"facts: the states' {name} are not the {name} given")


def _placed(mn, mode):
    """The data accesses an execution of ``mn`` in ``mode`` makes: a pointer's two bytes
    first, a read-modify-write's load and store."""
    data = 2 if mn in RMW_MNEMONICS else 1
    if mode in ("indx", "indy"):
        return 2 + data
    return data if mode in MEM_MODES else 0


def _formed(mode, operand, base, index):
    """The address an access in ``mode`` with ``operand`` forms from ``(base, index)``, None
    where its base is not the operand's."""
    if mode in ("absx", "absy"):
        return (base + index) & 0xFFFF if base == operand else None
    if mode in ("zpx", "zpy"):
        return (base + index) & 0xFF if base == operand else None
    if mode == "indy":
        return (base + index) & 0xFFFF
    return index if base < 0x100 else None


def _values_check(facts, code, stored):
    """Raise ValueError where the values of ``facts`` contradict the code: a fetch of a byte
    no executed instruction holds or no store writes, a data cell no store writes or that an
    executed instruction holds and no load reads, a scratch byte not both loaded and stored."""
    held = np.zeros(0x10000, bool)
    for pc in facts.executed:
        for k in range(max(int(LEN[code.mem[pc]]), 1)):
            held[(pc + k) & 0xFFFF] = True
    loaded = np.zeros(0x10000, bool)
    for (_, store), at in facts.accesses.items():
        if not store:
            loaded[list(at)] = True
    for name, inside in (("fetches", True), ("cells", False)):
        for a, values in sorted(getattr(facts, name).items()):
            if (
                not stored[a]
                or (held[a] != inside and not (held[a] and loaded[a]))
                or not values
                or not 0 <= min(values) <= max(values) <= 0xFF
            ):
                raise ValueError(f"facts: {name} of ${a:04X} that no run of it holds")
    bad = sorted(a for a in facts.scratch if not (stored[a] and loaded[a]))
    if bad:
        raise ValueError(f"facts: scratch ${bad[0]:04X} is not both loaded and stored")


def _overlaps(code, pcs, reached):
    """Raise ValueError where an instruction of ``pcs`` (ascending) holds the start of the
    next, unless their shared bytes may be written or an edge of the facts reaches both (a
    skip over the bytes)."""
    if pcs.size < 2:
        return
    ends = pcs[:-1] + np.maximum(LEN[code.mem[pcs[:-1]]], 1)
    for i in np.flatnonzero(pcs[1:] < ends):
        p, q, end = int(pcs[i]), int(pcs[i + 1]), int(ends[i])
        if code.moved[end] == code.moved[q] and not {p, q} <= reached:
            raise ValueError(f"facts: instructions at ${p:04X} and ${q:04X} overlap")

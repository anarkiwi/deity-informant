"""Run facts a caller gives the C generator: each instruction's data accesses and the edges
between instructions over the runs it claims, checked against the code they name
(docs/certified.md)."""

from dataclasses import MISSING, dataclass, field, fields

import numpy as np

from ..lifter import BRANCHES, MEM_MODES, MODE_LEN, OPCODES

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
        cells: ``{addr: values}`` each byte the runs stored held, ascending.
        scratch: the bytes the runs store before they load.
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
            {
                a: tuple(sorted(set(self.cells.get(a, ())) | set(other.cells.get(a, ()))))
                for a in self.cells.keys() | other.cells.keys()
            },
            self.scratch | other.scratch,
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

    def ran(self, pc):
        """Whether instruction ``pc`` runs."""
        return pc in self.executed

    def summary(self):
        """JSON-ready counts and the caller's records, for ``info["certified"]``."""
        return {
            "entries": {f"{pc:04x}": how for pc, how in sorted(self.proven.items())},
            "executed": len(self.executed),
            "sites": len(self.accesses),
            "certificates": list(self.certificates),
            "assumed": list(self.assumed),
        }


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

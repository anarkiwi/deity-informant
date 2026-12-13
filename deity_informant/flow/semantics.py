"""Each opcode's roles and dependences, compiled once from its P-Code (:func:`lifter.template`).

Slots: ``("L", k)`` the k-th loaded data byte, ``("S", k)`` the k-th stored one, ``("O", off)``
an operand byte; :func:`instance` binds them at an instruction (docs/flow.md, *Semantics*).
"""

from __future__ import annotations

from functools import lru_cache
from typing import NamedTuple

from jennings import isa

from .. import lifter

__all__ = ["DERIVED", "REGISTERS", "Role", "UNKNOWN", "deps", "instance", "of", "role", "roles"]

#: P-Code register offset to its name, flags without the ``F``.
REGISTERS = {
    vn[1]: name[1:] if len(name) == 2 and name[0] == "F" else name
    for name, vn in vars(lifter).items()
    if isinstance(vn, list) and len(vn) == 3 and vn[0] == "r"
}
DATA = ("A", "X", "Y")
#: Mnemonics whose value outputs are new values, not a copy of an input's: value semantics.
DERIVED = frozenset(
    {"AND", "ORA", "EOR", "ASL", "LSR", "ROL", "ROR", "BIT"}
    | {"ANC", "ALR", "ARR", "SBX", "SLO", "SRE", "RLA", "RRA"}
)
BITWISE = {"INT_AND": "and", "INT_OR": "or", "INT_XOR": "xor"}


class Role(NamedTuple):
    """An opcode's roles (docs/flow.md, *Semantics*): what it reads, writes, loads, stores,
    its stack use, control kind and value class."""

    mn: str
    mode: str
    len: int
    reads: frozenset
    writes: frozenset
    loads: int
    stores: int
    rmw: bool
    stack: str | None
    ctrl: tuple
    value: str
    arg: object
    compares: bool
    stored: str | None
    mstep: int = 0
    wild: bool = False
    const: tuple = ()


def _name(off):
    return REGISTERS.get(off, f"r{off}")


class _Exec:  # pylint: disable=too-few-public-methods
    """The symbolic run of one template: per location its inputs and defining expression."""

    def __init__(self, t):
        self.t = t
        self.regs, self.uniq, self.rtree, self.utree = {}, {}, {}, {}

    def src(self, vn, at):
        """The inputs of varnode ``vn`` read at ``at`` (op, input)."""
        space, off, _ = vn
        if space == "c":
            prov = self.t.prov
            return frozenset(("O", o) for o in prov[at][0]) if at in prov else frozenset()
        if space == "u":
            return self.uniq.get(off, frozenset())
        return self.regs.get(off, frozenset((_name(off),)))

    def tree(self, vn, at):
        """The expression of varnode ``vn`` read at ``at``."""
        space, off, _ = vn
        if space == "c":
            return ("O", self.t.prov[at][0]) if at in self.t.prov else ("c", off)
        if space == "u":
            return self.utree.get(off, ("?",))
        return self.rtree.get(off, ("r", _name(off)))


@lru_cache(maxsize=None)
def _compile(op):
    """``(outs, addrs, trees)`` of ``op``: inputs per output in P-Code order, ``[(store, slot,
    inputs, by the stack pointer)]`` per data byte, the expression defining each output."""
    t = lifter.template(op)
    dummy = lifter.bus_only(t.ops)
    ex = _Exec(t)
    outs, trees, addrs = {}, {}, []
    nl = ns = 0
    sp = False
    for i, (mn, dst, ins) in enumerate(t.ops):
        if i in dummy:
            continue
        if mn in ("LOAD", "STORE"):
            sp = "SP" in _reads(ex.tree(ins[0], (i, 0)))
        if mn == "STORE":
            for _ in range(ins[1][2]):
                slot = ("S", ns)
                ns += 1
                outs[slot], trees[slot] = ex.src(ins[1], (i, 1)), ex.tree(ins[1], (i, 1))
                addrs.append((True, slot, ex.src(ins[0], (i, 0)), sp))
            continue
        load = mn == "LOAD"
        got = frozenset().union(*(ex.src(vn, (i, j)) for j, vn in enumerate(ins) if j or not load))
        if load:
            slots = [("L", nl + k) for k in range(dst[2])]
            nl += dst[2]
            addrs.extend((False, a, ex.src(ins[0], (i, 0)), sp) for a in slots)
            got |= frozenset(slots)
            node = slots[0] if len(slots) == 1 else ("LOAD", *slots)
        elif mn == "COPY":
            node = ex.tree(ins[0], (i, 0))
        else:
            node = (mn, *(ex.tree(vn, (i, j)) for j, vn in enumerate(ins)))
        if dst[0] == "r":
            ex.regs[dst[1]], ex.rtree[dst[1]] = got, node
            outs[_name(dst[1])], trees[_name(dst[1])] = got, node
        else:
            ex.uniq[dst[1]], ex.utree[dst[1]] = got, node
    if t.ctrl[0] == "br":
        outs["PC"] = ex.regs.get(t.ctrl[1], frozenset((_name(t.ctrl[1]),)))
    return outs, tuple(addrs), trees


def _reads(node):
    """The register names an expression reads."""
    if node[0] == "r":
        return {node[1]}
    if node[0] in ("L", "O", "c", "?"):
        return set()
    out = set()
    for x in node[1:]:
        out |= _reads(x)
    return out


def deps(op):
    """``(outs, addrs)`` of ``op``: ``{output: inputs}`` in the order its P-Code sets them (a
    branch's condition as ``"PC"``), and ``[(store, slot, address inputs)]`` per data byte."""
    outs, addrs, _ = _compile(op)
    return outs, [(s, slot, ins) for s, slot, ins, _ in addrs]


def instance(op, loads, stores, operands):
    """``({output: {inputs}}, [(store, location, {inputs}, [loaded inputs])])`` of ``op`` with
    its load and store slots at ``loads`` and ``stores`` (a slot past them is none) and its
    operand bytes ``{offset: location}``; the address's loaded inputs in slot order."""
    outs, addrs, _ = _compile(op)

    def bind(x):
        if isinstance(x, tuple):
            kind, k = x
            if kind == "L":
                return loads[k] if k < len(loads) else None
            if kind == "S":
                return stores[k] if k < len(stores) else None
            return operands.get(k)
        return x

    def binds(xs):
        return {y for y in map(bind, xs) if y is not None}

    defs = {}
    for o, ins in outs.items():
        b = bind(o)
        if b is not None:
            defs[b] = binds(ins)
    acc = []
    for store, slot, ins, _ in addrs:
        at = bind(slot)
        if at is not None:
            ptr = sorted(x[1] for x in ins if isinstance(x, tuple) and x[0] == "L")
            acc.append((store, at, binds(ins), [loads[k] for k in ptr if k < len(loads)]))
    return defs, acc


def _bare(node):
    """``node`` without masks of every bit of a byte."""
    while node[0] == "INT_AND" and node[2] == ("c", 255):
        node = node[1]
    return node


def _operand(node):
    return node[0] in ("L", "O")


def _shift(trees):
    """``(left, rotate)`` of a shift of ``A`` by one, through the carry where it rotates."""
    a = _bare(trees["A"])
    rot = a[0] == "INT_OR"
    core = _bare(a[1]) if rot else a
    if core[0] not in ("INT_LEFT", "INT_RIGHT") or core[1:] != (("r", "A"), ("c", 1)):
        return None
    return core[0] == "INT_LEFT", rot


def _one(trees, r, flags, stores):  # pylint: disable=too-many-return-statements
    """The value class of an opcode writing the one register ``r``, None where none fits."""
    t = _bare(trees[r])
    if t[0] in ("L", "O", "LOAD"):
        return "load", r
    if t[0] == "r" and t[1] in DATA and t[1] != r:
        return "move", (t[1], r)
    if t[0] in ("INT_ADD", "INT_SUB") and t[1] == ("r", r) and t[2] == ("c", 1):
        return "step", (r, 1 if t[0] == "INT_ADD" else -1)
    if r != "A":
        return None
    if t[0] in BITWISE and t[1] == ("r", "A") and _operand(t[2]):
        return ("logic" if "C" not in flags else "anc"), BITWISE[t[0]]
    inner = _bare(t[1]) if len(t) > 1 and isinstance(t[1], tuple) else ("?",)
    if t[0] == "INT_RIGHT" and inner[0] == "INT_AND" and "C" in flags:
        if inner[1] == ("r", "A") and _operand(inner[2]):
            return "alr", "and"
    if "C" not in flags or stores:
        return None
    shift = _shift(trees)
    if shift is not None:
        return "shift", shift
    z = trees.get("Z")
    if z and z[0] == "INT_EQUAL" and z[1][0] in ("INT_ADD", "INT_SUB"):
        return "arith", 1 if z[1][0] == "INT_ADD" else -1
    return None


def _value(trees, writes, stack, ctrl, stored):  # pylint: disable=too-many-return-statements
    """``(class, parameter)`` of the value an opcode computes (:func:`role`)."""
    data = sorted((r for r in writes if r in DATA), key=DATA.index)
    flags = {f for f in writes if f in ("C", "N", "Z")}
    if ctrl == "rti":
        return "flags", None
    if ctrl in ("jsr", "rts", "brk", "jam", "jmp", "jmpind", "br"):
        return "inert", None
    if stack == "push":
        return "push", "A" if stored == {"A"} else None
    if stack == "pull":
        return "pull", "A" if "A" in data else None
    if not data and "SP" in writes:
        return "sp", None
    if not data and not flags:
        return "inert", None
    got = _one(trees, data[0], flags, stored) if len(data) == 1 else None
    if got is not None:
        return got
    if data == ["A", "X"] and trees["A"] == trees["X"] and _bare(trees["A"])[0] in ("L", "LOAD"):
        return "lax", None
    if data:
        return "clobber", tuple(data)
    if writes == {"C"}:
        return "carry", trees["C"]
    return ("flags" if "C" in flags else "nz"), None


@lru_cache(maxsize=None)
def role(op):
    """The :class:`Role` of opcode ``op`` (its value classes: docs/flow.md, *Semantics*)."""
    mn, mode = isa.OPCODES[op]
    t = lifter.template(op)
    outs, addrs, trees = _compile(op)
    writes = frozenset(o for o in outs if isinstance(o, str) and o != "PC")
    reads = frozenset(
        x for ins in outs.values() for x in ins if isinstance(x, str) and x != "PC"
    ) | frozenset(x for _, _, ins, _ in addrs for x in ins if isinstance(x, str))
    loads = sum(1 for s, _, _, sp in addrs if not s and not sp)
    stores = [slot for s, slot, _, sp in addrs if s and not sp]
    pushes = [slot for s, slot, _, sp in addrs if s and sp]
    stack = "push" if pushes else "pull" if any(not s and sp for s, _, _, sp in addrs) else None
    stored = {x for slot in stores + pushes for x in outs[slot]}
    value, arg = _value(trees, writes, stack, t.ctrl[0], stored if stores or pushes else set())
    compares = "C" in writes and not writes & set(DATA) and bool(outs["C"] & set(DATA))
    if value == "flags" and compares and not stores:
        value, arg = "compare", next(r for r in DATA if r in outs["C"])
    step = trees.get(("S", 0))
    wild = any(s and not sp and ins & outs[slot] & set(DATA) for s, slot, ins, sp in addrs)
    return Role(
        mn=mn,
        mode=mode,
        len=t.len,
        reads=reads,
        writes=writes,
        loads=loads,
        stores=len(stores),
        rmw=bool(stores) and loads > 0,
        stack=stack,
        ctrl=t.ctrl,
        value=value,
        arg=arg,
        compares=compares,
        stored=next(iter(stored)) if len(stored) == 1 and stored <= set(DATA) else None,
        mstep=_mstep(step) if len(stores) == 1 and loads else 0,
        wild=wild,
        const=tuple((o, t[1]) for o, t in trees.items() if isinstance(o, str) and t[0] == "c"),
    )


def _mstep(t):
    """The step a stored byte takes from the loaded one (``+1``, ``-1``), else 0."""
    if t and t[0] in ("INT_ADD", "INT_SUB") and t[1:] == (("L", 0), ("c", 1)):
        return 1 if t[0] == "INT_ADD" else -1
    return 0


@lru_cache(maxsize=None)
def of(mn, mode):
    """The :class:`Role` of the opcodes of mnemonic ``mn`` in ``mode`` (``?``: unknown)."""
    for op in range(256):
        if isa.OPCODES[op] == (mn, mode):
            return role(op)
    return UNKNOWN


def roles():
    """Every opcode's :class:`Role`."""
    return [role(op) for op in range(256)]


#: The role of an instruction whose opcode is unknown: it may write every register.
UNKNOWN = Role(
    "?", "impl", 1, frozenset(), frozenset(), 0, 0, False, None, ("next",), "?", None, False, None
)

"""Index ranges from the code (docs/extents.md, *Index ranges*).

A forward value-set analysis of ``A``, ``X`` and ``Y`` over a program's instructions: immediates,
transfers, steps, masks and shifts, refined on the edges of branches on a compare with an immediate
or on a register's sign or zero; a byte the code stored at a constant address gives what it stored.
With the values the run facts give each memory operand (:func:`of_facts` ``flow``), a load takes
them and an operation with it maps them: the value flow, song data and not the code's.
"""

from __future__ import annotations

import collections
import math
from dataclasses import dataclass, field

import numpy as np
from jennings import isa

from . import masks

__all__ = ["Code", "Range", "analyse", "index_ranges", "of_facts", "of_lift", "operand_values"]

V = np.arange(256)
FULL = np.ones(256, dtype=bool)
FULL.flags.writeable = False
EMPTY = np.zeros(256, dtype=bool)
EMPTY.flags.writeable = False
NAMES = ("A", "X", "Y")
LOADS = {"LDA": 0, "LDX": 1, "LDY": 2}
MOVES = {"TAX": (0, 1), "TAY": (0, 2), "TXA": (1, 0), "TYA": (2, 0)}
STEPS = {"INX": (1, 1), "INY": (2, 1), "DEX": (1, -1), "DEY": (2, -1)}
COMPARES = {"CMP": 0, "CPX": 1, "CPY": 2}
LOGIC = {"AND": np.bitwise_and, "ORA": np.bitwise_or, "EOR": np.bitwise_xor}
#: Mnemonics writing registers no other rule models: the registers each makes any byte.
CLOBBERS = {
    "LAS": (0, 1),
    "LXA": (0, 1),
    "ANE": (0,),
    "ARR": (0,),
    "ISC": (0,),
    "SLO": (0,),
    "RLA": (0,),
    "SRE": (0,),
    "RRA": (0,),
    "SBX": (1,),
    "TSX": (1,),
}
#: Instructions leaving the registers and flags as they are.
INERT = frozenset(
    {"STA", "STX", "STY", "SAX", "SHA", "SHX", "SHY", "NOP", "CLD", "CLI", "CLV", "SED", "SEI"}
    | {"JMP", "JSR", "RTS", "BRK", "JAM"}
    | {"BCC", "BCS", "BEQ", "BNE", "BMI", "BPL", "BVC", "BVS"}
)
#: Per branch the flag it tests and the value of that flag taking it.
BRANCHES = {
    "BCC": ("C", 0),
    "BCS": ("C", 1),
    "BEQ": ("Z", 1),
    "BNE": ("Z", 0),
    "BPL": ("N", 0),
    "BMI": ("N", 1),
}
RETURNS = frozenset({"RTS", "RTI"})
STORES = {"STA": 0, "STX": 1, "STY": 2}
#: Instructions writing memory.
WRITES = frozenset(
    {"STA", "STX", "STY", "SAX", "SHA", "SHX", "SHY", "TAS", "INC", "DEC", "ASL", "LSR"}
    | {"ROL", "ROR", "SLO", "RLA", "SRE", "RRA", "DCP", "ISC"}
)
ENDS = frozenset({"BRK", "JAM"})
DEPTH = 16


def one(v):
    """The set holding byte ``v`` alone."""
    out = EMPTY.copy()
    out[v & 0xFF] = True
    return out


def image(s, table):
    """The set of ``table[v]`` over the bytes ``v`` of set ``s``."""
    out = EMPTY.copy()
    out[table[s]] = True
    return out


@dataclass(frozen=True)
class Range:
    """The bytes an index may hold at an instruction (``values``, ascending) and why."""

    values: tuple
    why: tuple

    @property
    def bounded(self):
        """Whether the code limits the index short of every byte."""
        return len(self.values) < 256

    @property
    def stride(self):
        """The gcd of the gaps between the values (1 for one value)."""
        return math.gcd(*(b - a for a, b in zip(self.values, self.values[1:]))) or 1

    def json(self):
        """JSON-ready record: the values' hull, count and stride, and why."""
        lo, hi = (self.values[0], self.values[-1]) if self.values else (None, None)
        return {
            "lo": lo,
            "hi": hi,
            "count": len(self.values),
            "stride": self.stride,
            "why": list(self.why),
        }


@dataclass
class State:  # pylint: disable=too-many-instance-attributes
    """What the analysis knows before an instruction: each register's bytes and why; the carry's
    values; the registers the N and Z flags reflect; the compare they reflect; the stack; per
    byte of a constant address the code stored on every path, its bytes and why; per register
    loaded from a table by another, that index register and the load (``src``), so a branch
    on the loaded value keeps the indexes whose entries take it."""

    regs: tuple
    why: tuple
    carry: frozenset = frozenset({0, 1})
    nz: frozenset = frozenset()
    cmp: tuple | None = None
    stack: tuple | None = ()
    mem: dict = field(default_factory=dict)
    src: tuple = (None, None, None)

    def same(self, o):
        """Whether ``o`` knows exactly what this does."""
        return (
            all(np.array_equal(a, b) for a, b in zip(self.regs, o.regs))
            and self.why == o.why
            and (self.carry, self.nz, self.cmp, self.src) == (o.carry, o.nz, o.cmp, o.src)
            and _stack_same(self.stack, o.stack)
            and self.mem.keys() == o.mem.keys()
            and all(
                np.array_equal(v, o.mem[a][0]) and w == o.mem[a][1]
                for a, (v, w) in self.mem.items()
            )
        )

    def join(self, o):
        """What holds on either path."""
        regs = tuple(a | b for a, b in zip(self.regs, o.regs))
        why = tuple(_why(r, a | b) for r, a, b in zip(regs, self.why, o.why))
        stack = None
        if self.stack is not None and o.stack is not None and len(self.stack) == len(o.stack):
            stack = tuple((a | b, x | y) for (a, x), (b, y) in zip(self.stack, o.stack))
        mem = {}
        for a in self.mem.keys() & o.mem.keys():
            v = self.mem[a][0] | o.mem[a][0]
            if not v.all():
                mem[a] = (v, self.mem[a][1] | o.mem[a][1])
        return State(
            regs,
            why,
            self.carry | o.carry,
            self.nz & o.nz,
            self.cmp if self.cmp == o.cmp else None,
            stack,
            mem,
            tuple(a if a == b else None for a, b in zip(self.src, o.src)),
        )

    def with_(self, **kw):
        """A copy with fields ``kw`` replaced."""
        keys = ("regs", "why", "carry", "nz", "cmp", "stack", "mem", "src")
        d = {k: getattr(self, k) for k in keys}
        d.update(kw)
        return State(**d)

    def set(self, i, v, why=frozenset(), nz=True):
        """A copy with register ``i`` holding ``v`` for reasons ``why``; the flags reflect it
        where ``nz``."""
        kw = {"nz": frozenset({i}), "cmp": None} if nz else {}
        src = tuple(None if j == i or (x and x[0] == i) else x for j, x in enumerate(self.src))
        return self._reg(i, v, why).with_(src=src, **kw)

    def narrow(self, i, v, why):
        """A copy with register ``i`` narrowed to ``v`` for reason ``why``, its source kept."""
        return self._reg(i, v, self.why[i] | {why})

    def _reg(self, i, v, why):
        regs, whys = list(self.regs), list(self.why)
        regs[i], whys[i] = v, _why(v, why)
        return self.with_(regs=tuple(regs), why=tuple(whys))

    def loaded(self, i, j, pc):
        """A copy noting register ``i`` loaded at ``pc`` from a table indexed by ``j``."""
        src = list(self.src)
        src[i] = (j, pc)
        return self.with_(src=tuple(src))


def _stack_same(a, b):
    if a is None or b is None:
        return a is b
    return len(a) == len(b) and all(
        np.array_equal(x, y) and wx == wy for (x, wx), (y, wy) in zip(a, b)
    )


def _why(v, why):
    """``why`` where ``v`` holds fewer than every byte, else none."""
    return frozenset() if v.all() else frozenset(why)


def top(stack=()):
    """The state knowing nothing of the registers, with ``stack``."""
    return State((FULL, FULL, FULL), (frozenset(),) * 3, stack=stack)


@dataclass
class Code:  # pylint: disable=too-many-instance-attributes
    """A program as the analysis reads it.

    ``forms``: per instruction start its forms ``(mnemonic, mode, operand)``, the operand None
    where a store may change it; ``succ`` its successors; ``calls`` per ``JSR`` modelled as a call
    its callees and return address, ``rets`` per return the callees it returns from; ``values``
    per instruction the bytes its memory operand (or patched immediate) may hold, the value flow;
    ``tables`` per indexed load the bytes each index's entry may hold (a row per index).
    """

    forms: dict
    succ: dict
    entries: list
    calls: dict = field(default_factory=dict)
    rets: dict = field(default_factory=dict)
    maydef: dict = field(default_factory=dict)
    decimal: bool = False
    volatile: tuple = ()
    consts: dict = field(default_factory=dict)
    values: dict = field(default_factory=dict)
    tables: dict = field(default_factory=dict)


def _pairs(a, b, op):
    """The set of ``op(x, y)`` over the bytes ``x`` of set ``a`` and ``y`` of set ``b``."""
    out = EMPTY.copy()
    out[op(np.flatnonzero(a)[:, None], np.flatnonzero(b)[None, :]) & 0xFF] = True
    return out


def _shift(s, i, mn, pc, mode):
    """``ASL``/``LSR``/``ROL``/``ROR``: of the accumulator (``mode`` ``acc``) or memory."""
    if mode != "acc":
        return s.with_(carry=frozenset({0, 1}), nz=frozenset(), cmp=None)
    v, out = s.regs[i], EMPTY.copy()
    for c in s.carry:
        res = {
            "ASL": (V << 1) & 0xFF,
            "LSR": V >> 1,
            "ROL": ((V << 1) & 0xFF) | c,
            "ROR": (V >> 1) | (c << 7),
        }[mn]
        out |= image(v, res)
    bit = (V >> 7) if mn in ("ASL", "ROL") else (V & 1)
    carry = np.unique(bit[v]).tolist()
    return s.set(i, out, s.why[i] | {f"${pc:04X} {mn}"}).with_(carry=frozenset(carry))


def _arith(s, mn, opd, pc, decimal, vals=None):
    """``ADC``/``SBC`` with an immediate ``opd`` (None: memory or patched, whose bytes ``vals``
    gives where the value flow has them)."""
    if decimal or (opd is None and vals is None):
        return s.set(0, FULL).with_(carry=frozenset({0, 1}))
    ops = np.array([opd]) if opd is not None else np.flatnonzero(vals)
    a, out, carry = np.flatnonzero(s.regs[0])[:, None], EMPTY.copy(), set()
    for c in s.carry:
        raw = a + ops[None, :] + c if mn == "ADC" else a - ops[None, :] - 1 + c
        out[raw & 0xFF] = True
        carry |= set(np.unique(raw > 0xFF if mn == "ADC" else raw >= 0).astype(int).tolist())
    sign = "+" if mn == "ADC" else "-"
    what = f"#${opd:02X}" if opd is not None else "its operand's values"
    return s.set(0, out, s.why[0] | {f"${pc:04X} {mn} {what} ({sign})"}).with_(
        carry=frozenset(carry)
    )


def held(a, volatile=()):
    """Whether the analysis follows the byte at ``a``: none of the stack page or ``volatile``."""
    return not 0x100 <= a < 0x200 and not masks.within(a, volatile)


def _memory(s, pc, form, volatile):
    """The bytes of constant addresses known after ``form`` at ``pc`` from state ``s``."""
    mn, mode, opd = form
    if mn not in WRITES or mode in ("acc", "impl", "imm"):
        return s.mem
    if mode in ("abs", "zp") and opd is not None:
        mem, old = dict(s.mem), s.mem.get(opd)
        mem.pop(opd, None)
        if mn in STORES and held(opd, volatile) and not s.regs[STORES[mn]].all():
            mem[opd] = (s.regs[STORES[mn]], s.why[STORES[mn]])
        elif mn in ("INC", "DEC") and old is not None:
            mem[opd] = (np.roll(old[0], 1 if mn == "INC" else -1), old[1] | {f"${pc:04X} {mn}"})
        return mem
    if mode in INDEXED and opd is not None and mn not in ("SHA", "SHX", "SHY", "TAS"):
        wrap = 0xFF if mode in ("zpx", "zpy") else 0xFFFF
        hit = {(opd + int(v)) & wrap for v in np.flatnonzero(s.regs[INDEXED[mode]])}
        return {a: x for a, x in s.mem.items() if a not in hit}
    return {}


def _load(s, pc, mode, opd, consts, values=None):
    """``(bytes, why)`` an instruction of ``mode`` and operand ``opd`` at ``pc`` loads: an
    immediate a store may patch takes the bytes the code stored there; a byte of ``consts``
    (an instruction's no store writes) its own; any other the bytes ``values`` gives it (the
    value flow), else every byte."""
    if mode == "imm" and opd is not None:
        return one(opd), {f"${pc:04X} loads #${opd:02X}"}
    at = (pc + 1) & 0xFFFF if mode == "imm" else opd if mode in ("abs", "zp") else None
    if at in s.mem:
        v, why = s.mem[at]
        return v, why | {f"${pc:04X} loads ${at:04X}"}
    if at is not None and at in consts:
        return one(consts[at]), {f"${pc:04X} loads code byte ${at:04X}"}
    if values and pc in values:
        return values[pc], {f"${pc:04X} loads the values its operand holds in the runs"}
    return FULL, frozenset()


def apply(s, pc, form, code=None):
    """The state after the instruction at ``pc`` of ``form`` from state ``s`` in ``code``
    (:class:`Code`: its decimal mode, volatile ranges and constant instruction bytes)."""
    code = code or Code({}, {}, [])
    out = _registers(s, pc, form, code)
    mem = _memory(s, pc, form, code.volatile) if form[0] != "?" else {}
    return out if mem is out.mem else out.with_(mem=mem)


def _registers(s, pc, form, code):  # pylint: disable=too-many-return-statements,too-many-branches
    """The registers and flags after the instruction at ``pc`` of ``form`` from state ``s``."""
    mn, mode, opd = form
    imm = opd if mode == "imm" else None
    if mn in INERT:
        return s
    if mn in LOADS:
        out = s.set(LOADS[mn], *_load(s, pc, mode, opd, code.consts, code.values))
        return out.loaded(LOADS[mn], INDEXED[mode], pc) if pc in code.tables else out
    if mn == "LAX":
        v, why = _load(s, pc, mode, opd, code.consts, code.values)
        out = s.set(0, v, why).set(1, v, why).with_(nz=frozenset({0, 1}))
        if pc in code.tables:
            out = out.loaded(0, INDEXED[mode], pc).loaded(1, INDEXED[mode], pc)
        return out
    if mn in MOVES:
        a, b = MOVES[mn]
        out = s.set(b, s.regs[a], s.why[a]).with_(nz=frozenset({a, b}))
        return out.loaded(b, *s.src[a]) if s.src[a] and s.src[a][0] != b else out
    if mn == "TXS":
        return s.with_(stack=None)
    if mn in STEPS:
        i, d = STEPS[mn]
        return s.set(i, np.roll(s.regs[i], d), s.why[i] | {f"${pc:04X} {mn}"})
    if mn in LOGIC:
        vals = code.values.get(pc) if imm is None else None
        if vals is not None:
            why = s.why[0] | {f"${pc:04X} {mn} its operand's values"}
            return s.set(0, _pairs(s.regs[0], vals, LOGIC[mn]), why)
        if imm is None:
            if mn != "AND":
                return s.set(0, FULL)
            return s.set(0, V <= np.flatnonzero(s.regs[0]).max(initial=0), s.why[0])
        why = s.why[0] | {f"${pc:04X} {mn} #${imm:02X}"}
        return s.set(0, image(s.regs[0], LOGIC[mn](V, imm)), why)
    if mn in ("ANC", "ALR"):
        if imm is None:
            return s.set(0, FULL).with_(carry=frozenset({0, 1}))
        v = image(s.regs[0], V & imm)
        why = s.why[0] | {f"${pc:04X} {mn} #${imm:02X}"}
        bit = (V >> 7) if mn == "ANC" else (V & 1)
        carry = frozenset(np.unique(bit[v]).tolist())
        if mn == "ALR":
            v = image(v, V >> 1)
        return s.set(0, v, why).with_(carry=carry)
    if mn in ("ASL", "LSR", "ROL", "ROR"):
        return _shift(s, 0, mn, pc, mode)
    if mn in ("ADC", "SBC"):
        return _arith(s, mn, imm, pc, code.decimal, code.values.get(pc))
    if mn in COMPARES:
        i = COMPARES[mn]
        if imm is None:
            return s.with_(carry=frozenset({0, 1}), nz=frozenset(), cmp=None)
        carry = frozenset(np.unique(V[s.regs[i]] >= imm).astype(int).tolist())
        return s.with_(carry=carry, nz=frozenset(), cmp=(i, imm, True, pc))
    if mn in ("CLC", "SEC"):
        cmp = None if s.cmp is None else (*s.cmp[:2], False, s.cmp[3])
        return s.with_(carry=frozenset({int(mn == "SEC")}), cmp=cmp)
    if mn in ("INC", "DEC", "BIT"):
        return s.with_(nz=frozenset(), cmp=None)
    if mn in ("DCP", "RTI"):
        return s.with_(carry=frozenset({0, 1}), nz=frozenset(), cmp=None)
    if mn in ("PHA", "PHP"):
        item = (s.regs[0], s.why[0]) if mn == "PHA" else (FULL, frozenset())
        stack = None if s.stack is None or len(s.stack) >= DEPTH else (*s.stack, item)
        return s.with_(stack=stack)
    if mn in ("PLA", "PLP"):
        v, why, stack = FULL, frozenset(), None
        if s.stack:
            (v, why), stack = s.stack[-1], s.stack[:-1]
        if mn == "PLP":
            return s.with_(carry=frozenset({0, 1}), nz=frozenset(), cmp=None, stack=stack)
        return s.set(0, v, why).with_(stack=stack)
    if mn == "TAS":
        return s.with_(stack=None)
    out = s.with_(carry=frozenset({0, 1}), nz=frozenset(), cmp=None)
    for i in CLOBBERS.get(mn, (0, 1, 2)):
        out = out.set(i, FULL, nz=False)
    return out if mn in CLOBBERS else out.with_(stack=None)


def refine(s, pc, mn, taken, tables=None):
    """State ``s`` on the edge of branch ``mn`` at ``pc`` that is ``taken`` (or not); None
    where no value takes that edge. A register loaded from a table of ``tables`` keeps its
    index register to the indexes whose entries take the edge."""
    if mn not in BRANCHES:
        return s
    flag, want = BRANCHES[mn]
    want = want if taken else 1 - want
    if flag == "C":
        if want not in s.carry:
            return None
        s = s.with_(carry=frozenset({want}))
    if s.cmp is not None and (flag != "C" or s.cmp[2]):
        i, n, _, at = s.cmp
        test = {"C": V >= n, "Z": V == n, "N": ((V - n) & 0xFF) >= 0x80}[flag]
        regs = [i]
        why = f"${at:04X} compares {NAMES[i]} with #${n:02X}, ${pc:04X} {mn}"
    elif flag != "C" and s.nz:
        test = {"Z": V == 0, "N": V >= 0x80}[flag]
        regs = sorted(s.nz)
        why = f"${pc:04X} {mn} on {''.join(NAMES[i] for i in regs)}"
    else:
        return s
    test = test if want else ~test
    for i in regs:
        v = s.regs[i] & test
        if not v.any():
            return None
        if not np.array_equal(v, s.regs[i]):
            s = s.narrow(i, v, why)
        if s.src[i] and tables and s.src[i][1] in tables:
            j, at = s.src[i]
            keep = s.regs[j] & (tables[at] & v[None, :]).any(axis=1)
            if not keep.any():
                return None
            if not np.array_equal(keep, s.regs[j]):
                s = s.narrow(j, keep, f"{why}: the entries ${at:04X} loads")
    return s


def _target(pc, form):
    """The taken target of branch ``form`` at ``pc``, None where a store may change it."""
    opd = form[2]
    return None if opd is None else (pc + 2 + (opd - 256 if opd > 127 else opd)) & 0xFFFF


class _Run:
    """The fixpoint of :func:`analyse`."""

    def __init__(self, code):
        self.code = code
        self.IN, self.exit = {}, {}
        self.work, self.queued = collections.deque(), set()
        self.callers = collections.defaultdict(set)
        self.preds = collections.defaultdict(set)
        for pc, (callees, ret) in code.calls.items():
            self.preds[ret].add(pc)
            for f in callees:
                self.callers[f].add(pc)
                self.preds[f].add(pc)
        for pc, qs in code.succ.items():
            for q in qs:
                self.preds[q].add(pc)

    def put(self, pc, s):
        if s is None or pc not in self.code.forms:
            return
        old = self.IN.get(pc)
        new = s if old is None else old.join(s)
        if old is not None and old.same(new):
            return
        self.IN[pc] = new
        if pc not in self.queued:
            self.queued.add(pc)
            self.work.append(pc)

    def returned(self, pc, s):
        """The state at the return address of call ``pc`` from the state ``s`` before it."""
        callees, _ = self.code.calls[pc]
        if not callees:
            return top(s.stack).with_(carry=frozenset({0, 1}))
        got = None
        for f in callees:
            if f not in self.code.forms:
                return top(s.stack).with_(carry=frozenset({0, 1}))
            e = self.exit.get(f)
            if e is None:
                continue
            may = self.code.maydef.get(f, (0, 1, 2))
            regs = tuple(e.regs[i] if i in may else s.regs[i] for i in range(3))
            why = tuple(e.why[i] if i in may else s.why[i] for i in range(3))
            r = State(regs, why, e.carry, frozenset(), None, s.stack, e.mem)
            got = r if got is None else got.join(r)
        return got

    def leave(self, f, s):
        """Join state ``s`` before a return into callee ``f``'s exit; on a change, what each
        call of ``f`` returns to."""
        old = self.exit.get(f)
        new = s if old is None else old.join(s)
        if old is not None and old.same(new):
            return
        self.exit[f] = new
        for q in self.callers[f]:
            if q in self.IN:
                self.put(self.code.calls[q][1], self.returned(q, self.IN[q]))

    def step(self, pc):
        s, code = self.IN[pc], self.code
        for form in code.forms[pc]:
            mn = form[0]
            if pc in code.calls:
                callees, ret = code.calls[pc]
                for f in callees:
                    self.put(f, s.with_(nz=frozenset(), cmp=None, stack=()))
                self.put(ret, self.returned(pc, s))
                continue
            if mn in RETURNS and pc in code.rets:
                for f in code.rets[pc]:
                    self.leave(f, s)
                continue
            post = apply(s, pc, form, code)
            if mn == "JSR":
                post = post.with_(stack=_push(_push(post.stack)))
            elif mn in RETURNS:
                post = post.with_(stack=_pop(post.stack, 2 if mn == "RTS" else 3))
            taken = _target(pc, form) if form[1] == "rel" else None
            for q in code.succ.get(pc, ()):
                if taken is None or (q == taken) == (q == (pc + 2) & 0xFFFF):
                    self.put(q, post)
                else:
                    self.put(q, refine(post, pc, mn, q == taken, code.tables))

    def run(self):
        for e in self.code.entries:
            self.put(e, top())
        while True:
            while self.work:
                pc = self.work.popleft()
                self.queued.discard(pc)
                self.step(pc)
            unreached = [
                pc
                for pc in self.code.forms
                if pc not in self.IN and not self.preds[pc] & self.IN.keys()
            ]
            if not unreached:
                return self.IN
            for pc in unreached:
                self.put(pc, top(None))


def _push(stack):
    return None if stack is None or len(stack) >= DEPTH else (*stack, (FULL, frozenset()))


def _pop(stack, n):
    return None if stack is None or len(stack) < n else stack[: len(stack) - n]


def analyse(code):
    """``{pc: State}``: what holds before each instruction of :class:`Code` ``code`` on every
    path from its entries. An instruction no modelled edge reaches knows nothing; one whose
    edges no value takes is absent."""
    return _Run(code).run()


#: The index register of each indexed mode.
INDEXED = {"absx": 1, "zpx": 1, "absy": 2, "zpy": 2}


def index_ranges(code):
    """``{pc: Range}``: per indexed instruction of ``code`` the bytes its index may hold."""
    IN, out = analyse(code), {}
    for pc, forms in code.forms.items():
        got, why = EMPTY, set()
        for mn, mode, _ in forms:
            if mode in INDEXED and mn not in ("JMP", "JSR") and pc in IN:
                i = INDEXED[mode]
                got = got | IN[pc].regs[i]
                why |= IN[pc].why[i]
        if any(mode in INDEXED for _, mode, _ in forms):
            out[pc] = Range(tuple(int(v) for v in np.flatnonzero(got)), tuple(sorted(why)))
    return out


def _operand(mem, pc, n, fixed):
    """The operand of an ``n``-byte instruction at ``pc``, None where a byte is not ``fixed``."""
    if n == 1 or not all(fixed(pc + k) for k in range(1, n)):
        return None
    return mem[pc + 1] if n == 2 else mem[pc + 1] | mem[pc + 2] << 8


def _flow(pc, form, n, jumps):
    """The successors of ``form`` at ``pc`` (``n`` bytes) but calls and returns."""
    mn, mode, opd = form
    more = list(jumps.get(pc, ()))
    if mode == "rel":
        return [(pc + 2) & 0xFFFF, *([] if opd is None else [_target(pc, form)]), *more]
    if mn == "JMP":
        return [opd] if mode == "abs" and opd is not None else more
    if mn in RETURNS or mn in ENDS or mn == "JSR":
        return more
    return [(pc + n) & 0xFFFF]


def of_lift(
    image_, starts, constant, jumps, sets, funcs, entries, volatile=()
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """:class:`Code` of a lift: its instruction ``starts`` decoded from ``image_``, a byte not
    ``constant`` taking the values ``sets`` gives it (any where none), the computed transfers'
    targets ``jumps``; each ``JSR`` a call returning past it, the lifted functions' ``maydef``;
    a load of an instruction's ``constant`` byte its value."""
    mem, constant, jumps = bytes(image_), frozenset(constant), dict(jumps or {})
    forms, succ, calls, consts = {}, {}, {}, {}
    for pc in sorted(starts):
        ops = [mem[pc]] if pc in constant else sorted((sets or {}).get(pc, ()))
        got, nxt = [], []
        for op in ops or [mem[pc]]:
            mn, mode = isa.OPCODES[op]
            n = isa.MODE_LEN[mode]
            opd = _operand(mem, pc, n, constant.__contains__)
            form = (mn, mode, opd) if ops else ("?", "impl", None)
            got.append(form)
            consts.update((a, mem[a]) for a in range(pc, pc + n) if a in constant)
            if mn == "JSR" and ops:
                targets = [opd] if opd is not None and pc not in jumps else jumps.get(pc, [])
                calls[pc] = (sorted(set(targets)), (pc + 3) & 0xFFFF)
                continue
            nxt += (
                _flow(pc, (mn, mode, opd), n, jumps)
                if ops
                else [(pc + n) & 0xFFFF, *jumps.get(pc, ())]
            )
        forms[pc], succ[pc] = sorted(set(got)), sorted(set(nxt))
    may = collections.defaultdict(set)
    for fn in funcs:
        regs = fn.get("maydef")
        may[fn["pc"]] |= {0, 1, 2} if regs is None else {r for r in regs if r < 3}
    code = Code(forms, succ, sorted(set(entries)), calls, {}, dict(may))
    code.volatile = tuple(tuple(r) for r in volatile)
    code.decimal = any(mn == "SED" for fs in forms.values() for mn, _, _ in fs)
    code.rets, code.consts = _returns(code, jumps), consts
    return code


def _returns(code, jumps):
    """Per return instruction (no computed transfer) the callees whose bodies reach it."""
    rets = collections.defaultdict(set)
    for f in {f for callees, _ in code.calls.values() for f in callees}:
        seen, todo = {f}, [f]
        while todo:
            pc = todo.pop()
            if pc not in code.forms:
                continue
            if pc not in jumps and any(mn in RETURNS for mn, _, _ in code.forms[pc]):
                rets[pc].add(f)
            nxt = [code.calls[pc][1]] if pc in code.calls else code.succ.get(pc, ())
            for q in nxt:
                if q not in seen:
                    seen.add(q)
                    todo.append(q)
    return dict(rets)


#: Mnemonics whose register result takes their memory operand's value.
VALUED = frozenset({"LDA", "LDX", "LDY", "LAX", "ADC", "SBC", "AND", "ORA", "EOR"})


def held_values(P, a, img):
    """The bytes address ``a`` holds in the certified runs ``P`` from start image ``img``: its own
    where no store writes it, else the values the facts give the stored byte; None where
    neither bounds it (a volatile byte, the stack page, a stored byte of no proven values)."""
    if not held(a, P.volatile):
        return None
    if a in P.stored:
        got = P.f.cells.get(a)
        return None if not got else np.isin(V, list(got))
    return one(img[a])


def _reads(P, pc):
    """``[(image, addresses)]``: per start state of ``P`` the addresses the data load of the
    instruction at ``pc`` reads from it (its last load slot), every state's together where the
    facts keep no state's own."""
    per = [
        (m, st.get((pc, False), frozenset()), ss)
        for m, st, ss in zip(P.memories, P.f.states, P.f.state_slots or [{}] * len(P.memories))
    ]
    if len(per) != len(P.memories) or not per:
        loads = [at for _, st, at in P.accesses(pc) if not st]
        return [(m, loads[-1] if loads else frozenset()) for m in P.memories]
    out = []
    for m, at, ss in per:
        slots = sorted((i, x) for (q, st, i), x in ss.items() if q == pc and not st)
        out.append((m, slots[-1][1] if slots else at))
    return out


def operand_values(P):
    """``({pc: bytes}, {pc: rows})``: per executed instruction of ``P`` loading or combining a
    memory operand (or a patched immediate) the bytes that operand holds in the runs, each
    state's reads from its own image, where every byte it reads is bounded (:func:`held_values`;
    a patched immediate the values its fetches held); per indexed load of those, per index the
    bytes its entry holds (every byte for an index the runs never read it at)."""
    out, rows = {}, {}
    for pc, fs in P.insn.items():
        mn, mode = fs[0]["mn"], fs[0]["mode"]
        if len(fs) > 1 or mn not in VALUED or mode in ("impl", "acc"):
            continue
        if mode == "imm":
            got = P.f.fetches.get(pc + 1) if pc + 1 in P.stored else None
            if got:
                out[pc] = np.isin(V, list(got))
            continue
        base = _operand(P.mem, pc, isa.MODE_LEN[mode], lambda a: a not in P.stored)
        table = None
        if mn in LOADS or mn == "LAX":
            table = (
                np.zeros((256, 256), dtype=bool) if mode in INDEXED and base is not None else None
            )
        acc, ok, seen = EMPTY.copy(), False, set()
        for image_, at in _reads(P, pc):
            for a in at:
                v = held_values(P, a, image_)
                if v is None:
                    break
                acc |= v
                ok = True
                if table is not None:
                    y = (a - base) & (0xFF if mode in ("zpx", "zpy") else 0xFFFF)
                    if y < 256:
                        table[y] |= v
                        seen.add(y)
            else:
                continue
            ok = False
            break
        if ok:
            out[pc] = acc
            if table is not None:
                table[[y for y in range(256) if y not in seen]] = True
                rows[pc] = table
    return out, rows


def of_facts(P, flow=False):
    """:class:`Code` of the certified runs :class:`deity_informant.extents.Program` ``P``: the
    executed instructions in each form their fetches held, over the executed edges; with
    ``flow``, each memory operand's values in the runs (:func:`operand_values`)."""
    forms = {}
    for pc, fs in P.insn.items():
        got = []
        for v in fs:
            n = isa.MODE_LEN[v["mode"]]
            got.append((v["mn"], v["mode"], _operand(P.mem, pc, n, lambda a: a not in P.stored)))
        forms[pc] = sorted(set(got))
    succ = {pc: sorted(qs) for pc, qs in P.succ.items()}
    code = Code(forms, succ, list(P.entries))
    code.volatile = tuple(P.volatile)
    code.decimal = any(mn == "SED" for fs in forms.values() for mn, _, _ in fs)
    if flow:
        code.values, code.tables = operand_values(P)
    return code

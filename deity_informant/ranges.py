"""Index ranges from the code (docs/extents.md, *Index ranges*).

A forward value-set analysis of ``A``, ``X`` and ``Y`` (:mod:`.flow`), each opcode transferred by
its value class (:func:`.flow.semantics.role`) and refined on branch edges, its loads read through
a memory oracle (:mod:`.flow.memory`): the code's constants, or the runs' value flow.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from .flow import lattice as L
from .flow.graph import Graph, branch_target
from .flow import memory as oracles
from .flow.semantics import of
from .flow.solve import Summaries, solve

__all__ = ["Code", "Range", "analyse", "index_ranges", "of_facts", "of_lift", "solved"]

BYTES = L.ByteSet
FULL = BYTES.top
NAMES = ("A", "X", "Y")
IX = {"A": 0, "X": 1, "Y": 2}
ANY = frozenset({0, 1})
DEPTH = 16
#: The index register of each indexed mode.
INDEXED = {"absx": 1, "zpx": 1, "absy": 2, "zpy": 2}
V = np.arange(256)
GE = [BYTES.of(V >= n) for n in range(256)]
NEG = [BYTES.of(((V - n) & 0xFF) >= 0x80) for n in range(256)]
LOGIC = {"and": np.bitwise_and, "or": np.bitwise_or, "xor": np.bitwise_xor}
FLAGS = {8: "C", 9: "Z", 14: "N"}


def _shifted(left, rot, c):
    """Each byte shifted by one, ``left`` or right, the carry ``c`` in where it ``rot``-ates."""
    if left:
        return ((V << 1) & 0xFF) | (c if rot else 0)
    return (V >> 1) | ((c << 7) if rot else 0)


SHIFT = {(a, b, c): _shifted(a, b, c) for a in (True, False) for b in (True, False) for c in (0, 1)}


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
        return L.gaps(self.values)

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


REG = L.Why(L.BYTES)
STACK = L.Stack(REG, DEPTH)
MEM = L.Map(REG, "top")
FLAT = L.Flat()
TOPREG = (FULL, frozenset())


class State(NamedTuple):
    """Before an instruction: each register's bytes (:class:`.lattice.ByteSet`) and why; the
    carry's values; the registers N and Z reflect; the compare they reflect; the stack; per
    constant address stored on every path its bytes and why; per register its table load."""

    regs: tuple
    why: tuple
    carry: frozenset = ANY
    nz: frozenset = frozenset()
    cmp: tuple | None = None
    stack: tuple | None = ()
    mem: dict = {}  # pylint: disable=dangerous-default-value
    src: tuple = (None, None, None)

    def set(self, i, v, why=frozenset(), nz=True):
        """Register ``i`` holding ``v`` for ``why``; N and Z reflecting it where ``nz``."""
        src = tuple(None if j == i or (x and x[0] == i) else x for j, x in enumerate(self.src))
        s = self.reg(i, v, why)._replace(src=src)
        return s._replace(nz=frozenset({i}), cmp=None) if nz else s

    def reg(self, i, v, why):
        """Register ``i`` holding ``v`` for ``why`` (none where ``v`` is every byte)."""
        regs, whys = list(self.regs), list(self.why)
        regs[i], whys[i] = REG.of(v, why)
        return self._replace(regs=tuple(regs), why=tuple(whys))

    def loaded(self, i, j, pc):
        """Register ``i`` noted as loaded at ``pc`` from a table indexed by ``j``."""
        src = list(self.src)
        src[i] = (j, pc)
        return self._replace(src=tuple(src))


class RegState:  # pylint: disable=too-few-public-methods
    """The lattice of :class:`State`, built from :mod:`.flow.lattice`'s: the registers, stack
    items and stored bytes :class:`.lattice.Why` of bytes, the carry's values by union, the
    N/Z registers by intersection, the compare and table loads flat."""

    bottom = None

    @staticmethod
    def join(a, b):
        """What holds on either path."""
        regs = tuple(x | y for x, y in zip(a.regs, b.regs))
        why = tuple(REG.of(r, x | y)[1] for r, x, y in zip(regs, a.why, b.why))
        return State(
            regs,
            why,
            a.carry | b.carry,
            a.nz & b.nz,
            FLAT.join(a.cmp, b.cmp),
            STACK.join(a.stack, b.stack),
            MEM.join(a.mem, b.mem),
            tuple(map(FLAT.join, a.src, b.src)),
        )


def top(stack=()):
    """The state knowing nothing of the registers, with ``stack``."""
    return State((FULL, FULL, FULL), (frozenset(),) * 3, stack=stack)


class Code:
    """A program as the analysis reads it: its :class:`.flow.graph.Graph` ``graph`` and memory
    oracle ``memory`` (:mod:`.flow.memory`); ``decimal`` whether it may set decimal mode."""

    def __init__(self, graph, memory):
        self.graph, self.memory = graph, memory
        self.decimal = any(
            ("D", 1) in of(mn, mode).const for fs in graph.forms.values() for mn, mode, _ in fs
        )

    @property
    def forms(self):
        """Per instruction its forms ``(mnemonic, mode, operand)``."""
        return self.graph.forms


def _load(s, pc, mode, opd, mem):
    """``(bytes, why)`` a load of ``mode`` and operand ``opd`` at ``pc`` takes: an immediate
    its byte; a byte the code stored on every path, or a code byte, its own; else the oracle's
    value flow, else every byte."""
    if mode == "imm" and opd is not None:
        return 1 << opd, {f"${pc:04X} loads #${opd:02X}"}
    at = (pc + 1) & 0xFFFF if mode == "imm" else opd if mode in ("abs", "zp") else None
    if at in s.mem:
        v, why = s.mem[at]
        return v, why | {f"${pc:04X} loads ${at:04X}"}
    if at is not None and at in mem.consts:
        return 1 << mem.consts[at], {f"${pc:04X} loads code byte ${at:04X}"}
    if pc in mem.values:
        return mem.values[pc], {f"${pc:04X} loads the values its operand holds in the runs"}
    return FULL, frozenset()


def _memory(s, pc, r, opd, mem):
    """The bytes of constant addresses known after an instruction of role ``r``."""
    if not r.stores:
        return s.mem
    if r.mode in ("abs", "zp") and opd is not None:
        out, old = dict(s.mem), s.mem.get(opd)
        out.pop(opd, None)
        if r.value == "inert" and r.stored and mem.held(opd) and s.regs[IX[r.stored]] != FULL:
            i = IX[r.stored]
            out[opd] = (s.regs[i], s.why[i])
        elif r.value == "nz" and r.mstep and old is not None:
            out[opd] = (BYTES.roll(old[0], r.mstep), old[1] | {f"${pc:04X} {r.mn}"})
        return out
    if r.mode in INDEXED and opd is not None and not r.wild:
        wrap = 0xFF if r.mode in ("zpx", "zpy") else 0xFFFF
        hit = {(opd + v) & wrap for v in BYTES.values(s.regs[INDEXED[r.mode]])}
        return {a: x for a, x in s.mem.items() if a not in hit}
    return {}


def _bits(v, bit):
    """The values per-byte ``bit`` takes over the bytes of ``v``."""
    return frozenset(int(b) for b in np.unique(bit[BYTES.mask(v)]))


def _shift(s, r, pc):
    """A shift or rotate of ``A`` by one (``r.arg``: left, rotate) through the carry."""
    left, rot = r.arg
    v, out = s.regs[0], 0
    for c in s.carry:
        out |= BYTES.image(v, SHIFT[(left, rot, c)])
    carry = _bits(v, (V >> 7) if left else (V & 1))
    return s.set(0, out, s.why[0] | {f"${pc:04X} {r.mn}"})._replace(carry=carry)


def _arith(
    s, r, opd, pc, decimal, vals=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """``ADC``/``SBC`` (``r.arg`` the sign) with immediate ``opd``, else operand bytes ``vals``."""
    if decimal or (opd is None and vals is None):
        return s.set(0, FULL)._replace(carry=ANY)
    ops = np.array([opd]) if opd is not None else BYTES.array(vals)
    a, out, carry = BYTES.array(s.regs[0])[:, None], np.zeros(256, bool), set()
    for c in s.carry:
        raw = a + ops[None, :] + c if r.arg > 0 else a - ops[None, :] - 1 + c
        out[raw & 0xFF] = True
        carry |= set(np.unique(raw > 0xFF if r.arg > 0 else raw >= 0).astype(int).tolist())
    sign = "+" if r.arg > 0 else "-"
    what = f"#${opd:02X}" if opd is not None else "its operand's values"
    why = s.why[0] | {f"${pc:04X} {r.mn} {what} ({sign})"}
    return s.set(0, BYTES.of(out), why)._replace(carry=frozenset(carry))


def _logic(s, r, imm, pc, mem):
    """``AND``/``ORA``/``EOR`` (``r.arg``) with an immediate, the operand's values or memory."""
    vals = mem.values.get(pc) if imm is None else None
    if vals is not None:
        why = s.why[0] | {f"${pc:04X} {r.mn} its operand's values"}
        return s.set(0, BYTES.pairs(s.regs[0], vals, LOGIC[r.arg]), why)
    if imm is None:
        if r.arg != "and":
            return s.set(0, FULL)
        return s.set(0, BYTES.below(max(BYTES.high(s.regs[0]), 0)), s.why[0])
    why = s.why[0] | {f"${pc:04X} {r.mn} #${imm:02X}"}
    return s.set(0, BYTES.image(s.regs[0], LOGIC[r.arg](V, imm)), why)


def _anc(s, r, imm, pc):
    """``ANC``/``ALR``: ``A`` masked by the immediate, the carry its bit 7 or (shifted) bit 0."""
    if imm is None:
        return s.set(0, FULL)._replace(carry=ANY)
    v = BYTES.image(s.regs[0], V & imm)
    why = s.why[0] | {f"${pc:04X} {r.mn} #${imm:02X}"}
    carry = _bits(v, (V >> 7) if r.value == "anc" else (V & 1))
    if r.value == "alr":
        v = BYTES.image(v, V >> 1)
    return s.set(0, v, why)._replace(carry=carry)


def _loads(s, r, pc, form, mem):
    """A ``load`` or ``lax`` of role ``r``: its registers the operand's bytes."""
    v, why = _load(s, pc, form[1], form[2], mem)
    regs = (IX[r.arg],) if r.value == "load" else (0, 1)
    for i in regs:
        s = s.set(i, v, why)
    s = s._replace(nz=frozenset(regs)) if r.value == "lax" else s
    if pc in mem.rows:
        for i in regs:
            s = s.loaded(i, INDEXED[form[1]], pc)
    return s


def _registers(s, pc, form, code):  # pylint: disable=too-many-return-statements,too-many-branches
    """The registers and flags after the instruction at ``pc`` of ``form`` from state ``s``."""
    r = of(form[0], form[1])
    imm = form[2] if form[1] == "imm" else None
    k = r.value
    if k == "inert":
        return s
    if k in ("load", "lax"):
        return _loads(s, r, pc, form, code.memory)
    if k == "move":
        a, b = IX[r.arg[0]], IX[r.arg[1]]
        out = s.set(b, s.regs[a], s.why[a])._replace(nz=frozenset({a, b}))
        return out.loaded(b, *s.src[a]) if s.src[a] and s.src[a][0] != b else out
    if k == "sp":
        return s._replace(stack=None)
    if k == "step":
        i = IX[r.arg[0]]
        return s.set(i, BYTES.roll(s.regs[i], r.arg[1]), s.why[i] | {f"${pc:04X} {r.mn}"})
    if k == "logic":
        return _logic(s, r, imm, pc, code.memory)
    if k in ("anc", "alr"):
        return _anc(s, r, imm, pc)
    if k == "shift":
        return _shift(s, r, pc)
    if k == "arith":
        return _arith(s, r, imm, pc, code.decimal, code.memory.values.get(pc))
    if k == "compare":
        i = IX[r.arg]
        if imm is None:
            return s._replace(carry=ANY, nz=frozenset(), cmp=None)
        return s._replace(carry=_bits(s.regs[i], V >= imm), nz=frozenset(), cmp=(i, imm, True, pc))
    if k == "carry":
        cmp = None if s.cmp is None else (*s.cmp[:2], False, s.cmp[3])
        return s._replace(carry=frozenset({r.arg[1]}), cmp=cmp)
    if k in ("nz", "flags"):
        out = s._replace(nz=frozenset(), cmp=None)
        return out._replace(carry=ANY) if k == "flags" else out
    if k == "push":
        item = (s.regs[0], s.why[0]) if r.arg == "A" else TOPREG
        return s._replace(stack=STACK.push(s.stack, item))
    if k == "pull":
        v, why, stack = FULL, frozenset(), None
        if s.stack:
            (v, why), stack = s.stack[-1], s.stack[:-1]
        if r.arg != "A":
            return s._replace(carry=ANY, nz=frozenset(), cmp=None, stack=stack)
        return s.set(0, v, why)._replace(stack=stack)
    out = s._replace(carry=ANY, nz=frozenset(), cmp=None)
    for i in (IX[x] for x in r.arg) if k == "clobber" else (0, 1, 2):
        out = out.set(i, FULL, nz=False)
    return out if k == "clobber" else out._replace(stack=None)


def apply(s, pc, form, code):
    """The state after the instruction at ``pc`` of ``form`` from state ``s`` in ``code``."""
    out = _registers(s, pc, form, code)
    mem = _memory(s, pc, of(form[0], form[1]), form[2], code.memory) if form[0] != "?" else {}
    return out if mem is out.mem else out._replace(mem=mem)


def refine(s, pc, r, taken, rows=None):  # pylint: disable=too-many-locals
    """State ``s`` on the edge of branch role ``r`` at ``pc`` that is ``taken`` (or not), None
    where no value takes it; a register a table of ``rows`` filled keeps its index register to
    the indexes whose entries take the edge."""
    flag = FLAGS.get(r.ctrl[1]) if r.ctrl[0] == "br" else None
    if flag is None:
        return s
    want = r.ctrl[2] if taken else 1 - r.ctrl[2]
    if flag == "C":
        if want not in s.carry:
            return None
        s = s._replace(carry=frozenset({want}))
    if s.cmp is not None and (flag != "C" or s.cmp[2]):
        i, n, _, at = s.cmp
        test = {"C": GE[n], "Z": 1 << n, "N": NEG[n]}[flag]
        regs = [i]
        why = f"${at:04X} compares {NAMES[i]} with #${n:02X}, ${pc:04X} {r.mn}"
    elif flag != "C" and s.nz:
        test = {"Z": 1, "N": GE[0x80]}[flag]
        regs = sorted(s.nz)
        why = f"${pc:04X} {r.mn} on {''.join(NAMES[i] for i in regs)}"
    else:
        return s
    test = test if want else FULL ^ test
    for i in regs:
        v = s.regs[i] & test
        if not v:
            return None
        if v != s.regs[i]:
            s = s.reg(i, v, s.why[i] | {why})
        if s.src[i] and rows and s.src[i][1] in rows:
            j, at = s.src[i]
            row = rows[at]
            keep = sum(1 << y for y in BYTES.values(s.regs[j]) if row[y] & v)
            if not keep:
                return None
            if keep != s.regs[j]:
                s = s.reg(j, keep, s.why[j] | {f"{why}: the entries ${at:04X} loads"})
    return s


def _transfer(code):
    """The analysis' per-node transfer: per form ``(form, state after)``, a return to its
    callers ``("return", state before)``."""
    g = code.graph

    def transfer(pc, s):
        for form in g.forms[pc]:
            ctrl = of(form[0], form[1]).ctrl[0]
            if ctrl in ("rts", "rti") and pc in g.rets:
                yield "return", s
                continue
            post = apply(s, pc, form, code)
            if ctrl == "jsr":
                post = post._replace(stack=STACK.push(STACK.push(post.stack, TOPREG), TOPREG))
            elif ctrl in ("rts", "rti"):
                post = post._replace(stack=STACK.pop(post.stack, 2 if ctrl == "rts" else 3))
            yield form, post

    return transfer


def _refine(code):
    """The analysis' edge refinement: a branch's edge keeps the values taking it."""
    rows = code.memory.rows

    def edge(pc, form, q, post, _):
        if form[1] != "rel":
            return post
        taken = branch_target(pc, form[2])
        if taken is None or (q == taken) == (q == (pc + 2) & 0xFFFF):
            return post
        return refine(post, pc, of(form[0], form[1]), q == taken, rows)

    return edge


def _calls(code):
    """Calls by summary: a callee starts with no flags known and an empty stack; a call returns
    the callee's registers its ``maydef`` holds, the caller's others."""

    def leave(s, e, f):
        may = code.graph.maydef.get(f, (0, 1, 2))
        regs = tuple(e.regs[i] if i in may else s.regs[i] for i in range(3))
        why = tuple(e.why[i] if i in may else s.why[i] for i in range(3))
        return State(regs, why, e.carry, frozenset(), None, s.stack, e.mem)

    return Summaries(
        enter=lambda s: s._replace(nz=frozenset(), cmp=None, stack=()),
        leave=leave,
        unknown=lambda s: top(s.stack),
    )


def solved(code):
    """The fixpoint (:class:`.flow.solve.Result`) of the analysis over ``code``."""
    return solve(
        code.graph,
        RegState,
        _transfer(code),
        {e: top() for e in code.graph.entries},
        refine=_refine(code),
        calls=_calls(code),
        orphans=top(None),
    )


def analyse(code):
    """``{pc: State}``: what holds before each instruction of :class:`Code` ``code`` on every
    path from its entries; an instruction no modelled edge reaches knows nothing, one whose
    edges no value takes is absent."""
    return solved(code).IN


def index_ranges(code, IN=None):
    """``{pc: Range}``: per indexed instruction of ``code`` the bytes its index may hold."""
    IN, out = analyse(code) if IN is None else IN, {}
    for pc, forms in code.forms.items():
        got, why = 0, set()
        for mn, mode, _ in forms:
            if mode in INDEXED and pc in IN and of(mn, mode).ctrl[0] not in ("jmp", "jsr"):
                i = INDEXED[mode]
                got |= IN[pc].regs[i]
                why |= IN[pc].why[i]
        if any(mode in INDEXED for _, mode, _ in forms):
            out[pc] = Range(BYTES.values(got), tuple(sorted(why)))
    return out


def of_lift(
    image_, starts, constant, jumps, sets, funcs, entries, volatile=()
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """:class:`Code` of a lift (:meth:`.flow.graph.Graph.of_lift`), the code's constant bytes
    and the ``volatile`` ranges its memory oracle."""
    graph, consts = Graph.of_lift(image_, starts, constant, jumps, sets, funcs, entries)
    return Code(graph, oracles.CodeOnly(consts, volatile))


def of_facts(P, flow=False):
    """:class:`Code` of the certified runs :class:`deity_informant.extents.Program` ``P`` over
    its graph ``P.graph``; with ``flow``, each memory operand's values in the runs."""
    return Code(P.graph, oracles.Facts(P) if flow else oracles.CodeOnly({}, P.volatile))

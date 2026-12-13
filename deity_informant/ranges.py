"""Index ranges from the code (docs/extents.md, *Index ranges*).

A forward value-set analysis of ``A``, ``X``, ``Y`` and the flags (:mod:`.flow`), each opcode
transferred by its compiled value tables (:func:`.flow.semantics.image`) and refined on branch
edges by the flag's preimages, its loads read through a memory oracle (:mod:`.flow.memory`).
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple

from .flow import lattice as L
from .flow import memory as oracles
from .flow import semantics as S
from .flow.graph import Graph, branch_target
from .flow.semantics import of
from .flow.solve import Summaries, solve

__all__ = ["Code", "Range", "analyse", "index_ranges", "of_facts", "of_lift", "solved"]

BYTES = L.ByteSet
FULL = BYTES.top
NAMES = ("A", "X", "Y")
IX = {"A": 0, "X": 1, "Y": 2}
DEPTH = 16
#: The index register of each indexed mode.
INDEXED = {"absx": 1, "zpx": 1, "absy": 2, "zpy": 2}
#: The flag each branch tests, by its P-Code register.
FLAGS = {8: "C", 9: "Z", 14: "N", 13: "V"}
BRANCH = S.BRANCH_FLAGS
#: A flag's value set: bit ``w`` where it may be ``w``.
BOTH = 3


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
EMPTY = frozenset()
FLAGGED = frozenset(S.BRANCH_FLAGS)


def _at(f, i, w):
    """The bit offset in a preimage set of flag ``f``'s value ``w`` for register ``i``."""
    return ((f * 3 + i) * 2 + w) * 256


#: Per branch flag, value and register the mask of its preimage in a preimage set.
PRE = tuple(tuple(tuple(FULL << _at(f, i, w) for i in range(3)) for w in (0, 1)) for f in range(4))
#: Per register the multiplier spreading its bytes to each of its preimages.
SPREAD = tuple(sum(1 << _at(f, i, w) for f in range(4) for w in (0, 1)) for i in range(3))
#: Per branch flag, register and value the bit offset of the preimage.
AT = tuple(tuple(tuple(_at(f, i, w) for w in (0, 1)) for i in range(3)) for f in range(4))
#: Per branch flag, register and value set of the flag the multiplier spreading the register's
#: bytes to its preimages of those values.
SPREAD_FLAG = tuple(
    tuple(
        tuple(sum(1 << AT[f][i][w] for w in (0, 1) if fl >> w & 1) for fl in range(4))
        for i in range(3)
    )
    for f in range(4)
)
#: Per branch flag the mask keeping every other flag's preimages, and per register its own.
KEEP = tuple(~sum(PRE[f][w][i] for w in (0, 1) for i in range(3)) for f in range(4))
KEEP_REG = tuple(tuple(~(PRE[f][0][i] | PRE[f][1][i]) for i in range(3)) for f in range(4))
#: Per branch flag and value the mask clearing the flag's other value's preimages.
KEEP_VALUE = tuple(
    tuple(~(PRE[f][1 - w][0] | PRE[f][1 - w][1] | PRE[f][1 - w][2]) for w in (0, 1))
    for f in range(4)
)


@lru_cache(maxsize=None)
def _spread(flags):
    """Per register the multiplier spreading its bytes to its preimages of the values each
    branch flag may take (``flags``: per flag its value set)."""
    return tuple(
        sum(1 << _at(f, i, w) for f, fl in enumerate(flags) for w in (0, 1) if fl >> w & 1)
        for i in range(3)
    )


def unrelated(regs, flags):
    """The preimage set of registers ``regs`` unrelated to the branch flags: each register's
    preimage of ``w`` its values where the flag may be ``w`` (``flags``: per flag its value
    set)."""
    return sum(r * k for r, k in zip(regs, _spread(flags)))


def pre(rel, f, i, w):
    """Register ``i``'s preimage of flag ``f``'s value ``w`` in preimage set ``rel``."""
    return (rel >> _at(f, i, w)) & FULL


@lru_cache(maxsize=1 << 14)
def possible(rel):
    """Per branch flag of preimage set ``rel`` its value set."""
    return tuple(
        int(bool(rel & PRE[f][0][0])) | int(bool(rel & PRE[f][1][0])) << 1 for f in range(4)
    )


def _consistent(rel):
    """``rel`` with a flag value some register's preimage excludes excluded for every one."""
    for f in range(4):
        for w in (0, 1):
            m = PRE[f][w]
            if not (rel & m[0] and rel & m[1] and rel & m[2]):
                rel &= KEEP_VALUE[f][1 - w]
    return rel


class State(NamedTuple):
    """Before an instruction: each register's bytes and why; per branch flag (``C``, ``Z``,
    ``N``, ``V``) and register its preimages (``rel``: the bytes it holds where the flag is 0,
    and 1, :func:`pre`); the decimal flag's values; each flag's compare; the stack; per
    constant address stored on every path its bytes and why; per register its table load."""

    regs: tuple
    why: tuple
    rel: int
    d: int = 1
    fsrc: tuple = (None,) * 4
    stack: tuple | None = ()
    mem: dict = {}  # pylint: disable=dangerous-default-value
    src: tuple = (None, None, None)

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

    @property
    def flags(self):
        """Per branch flag its value set."""
        return possible(self.rel)


class RegState:  # pylint: disable=too-few-public-methods
    """The lattice of :class:`State`, built from :mod:`.flow.lattice`'s: the registers, stack
    items and stored bytes :class:`.lattice.Why` of bytes, the preimages and the decimal flag
    by union, the flag setters and table loads flat."""

    bottom = None

    @staticmethod
    def join(a, b):
        """What holds on either path."""
        regs = tuple(x | y for x, y in zip(a.regs, b.regs))
        why = tuple(EMPTY if r == FULL else x | y for r, x, y in zip(regs, a.why, b.why))
        return State(
            regs,
            why,
            a.rel | b.rel,
            a.d | b.d,
            (
                a.fsrc
                if a.fsrc == b.fsrc
                else tuple(x if x == y else None for x, y in zip(a.fsrc, b.fsrc))
            ),
            a.stack if a.stack == b.stack else STACK.join(a.stack, b.stack),
            a.mem if a.mem == b.mem else MEM.join(a.mem, b.mem),
            a.src if a.src == b.src else tuple(x if x == y else None for x, y in zip(a.src, b.src)),
        )


def top(stack=(), d=1):
    """The state knowing nothing of the registers and flags, with ``stack`` and the decimal
    flag's values ``d``."""
    regs = (FULL,) * 3
    return State(regs, (frozenset(),) * 3, unrelated(regs, (BOTH,) * 4), d, stack=stack)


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

    @property
    def unknown_d(self):
        """The decimal flag's values where nothing is known of it."""
        return BOTH if self.decimal else 1


def _load(s, pc, mode, opd, mem):
    """``(bytes, why, via, load)`` of the byte a load of ``mode`` and operand ``opd`` at ``pc``
    reads: an immediate its byte; a byte the code stored on every path, or a code byte, its
    own; else the oracle's value flow, else every byte; ``why`` the reasons it holds them
    before the load, ``load`` the load's own, ``via`` where they come from."""
    if mode == "imm" and opd is not None:
        return 1 << opd, frozenset(), "imm", f"${pc:04X} loads #${opd:02X}"
    at = (pc + 1) & 0xFFFF if mode == "imm" else opd if mode in ("abs", "zp") else None
    if at in s.mem:
        v, why = s.mem[at]
        return v, why, "mem", f"${pc:04X} loads ${at:04X}"
    if at is not None and at in mem.consts:
        return 1 << mem.consts[at], frozenset(), "code", f"${pc:04X} loads code byte ${at:04X}"
    if pc in mem.values:
        why = f"${pc:04X} loads the values its operand holds in the runs"
        return mem.values[pc], frozenset(), "runs", why
    return FULL, frozenset(), None, None


class _Op(NamedTuple):
    """One instruction's transfer: its PC, role, compiled values, opcode, operand and ``M``
    (:func:`_load`'s tuple)."""

    pc: int
    r: object
    v: object
    op: int
    opd: object
    m: tuple

    def step(self):
        """The reason the operation adds to the values it derives."""
        r, via = self.r, self.m[2]
        out = f"${self.pc:04X} {r.mn}"
        if not r.rmw and via == "imm" and self.opd is not None:
            out += f" #${self.opd:02X}"
        elif not r.rmw and via in ("runs", "imm"):
            out += " its operand's values"
        elif not r.rmw and via == "code":
            at = (self.pc + 1) & 0xFFFF if r.mode == "imm" else self.opd
            out += f" code byte ${at:04X}"
        if r.value == "arith":
            out += " (+)" if r.mn == "ADC" else " (-)"
        return out


def _operand(s, form, v, mem, pc):
    """``M`` of an instruction (:func:`_load`'s tuple): the pulled stack item for a pull."""
    if v.m == "stack":
        if s.stack:
            got, why = s.stack[-1]
            return got, why, "stack", None
        return FULL, frozenset(), None, None
    if v.m is None:
        return FULL, frozenset(), None, None
    return _load(s, pc, form[1], form[2], mem)


def _whys(s, o, x, out):
    """The reasons output ``out`` of :class:`_Op` ``o`` holds its values ``x``: a copy its
    input's; a derived value its register inputs', its ``M``'s and the operation's."""
    src = o.v.slots.get(out)
    if src is not None and src[0] == "in":
        if src[1] in IX:
            return s.why[IX[src[1]]]
        if src[1] == "M":
            return o.m[1] | ({o.m[3]} if o.m[3] else frozenset())
    axes = o.v.outs.get(out) or ()
    why = frozenset().union(*(s.why[IX[a]] for a in axes if a in IX))
    if "M" in axes:
        if o.m[2] is None:
            return why
        why |= o.m[1]
    return why | {o.step()} if x != FULL else why


def _sets(s, o, d):
    """The value sets of :class:`_Op` ``o``'s inputs in state ``s``, ``d`` the decimal flag's."""
    flags = s.flags if FLAGGED & set(o.v.inputs) else None
    got = []
    for a in o.v.inputs:
        if a in IX:
            got.append(s.regs[IX[a]])
        elif a == "M":
            got.append(o.m[0])
        elif a == "D":
            got.append(d)
        elif a in BRANCH:
            got.append(flags[BRANCH.index(a)])
        else:
            got.append(S.top(a))
    return tuple(got)


@lru_cache(maxsize=None)
def _shape(op):
    """``(flags, others, regs)`` of opcode ``op``: the branch flags it writes, those it does
    not, and per register it writes its register inputs."""
    v = S.values(op)
    flags = tuple(f for f, n in enumerate(BRANCH) if n in v.outs)
    regs = tuple(
        (i, tuple(IX[a] for a in v.outs[n] or () if a in IX))
        for i, n in enumerate(NAMES)
        if n in v.outs
    )
    return flags, tuple(f for f in range(4) if f not in flags), regs


@lru_cache(maxsize=1 << 16)
def _image(op, sets):
    """``(outs, packed, spread, keep)``: :func:`.flow.semantics.image` of ``op`` from ``sets``,
    the preimages it relates packed, per register the multiplier of its values to the
    preimages of written flags it is unrelated to, and the mask clearing the written flags'."""
    outs, rel = S.image(op, sets)
    packed, keep, spread = 0, -1, [0, 0, 0]
    for f in _shape(op)[0]:
        name = BRANCH[f]
        keep &= KEEP[f]
        fl = outs[name]
        for i in range(3):
            p = rel.get((name, NAMES[i]))
            if p is None:
                spread[i] |= sum(1 << AT[f][i][w] for w in (0, 1) if fl >> w & 1)
            else:
                packed |= p[0] << AT[f][i][0] | p[1] << AT[f][i][1]
    return outs, packed, tuple(spread), keep


def _carried(rel, op, sets, i, f):
    """Register ``i``'s preimages of branch flag ``f`` after opcode ``op``, which writes the
    register but not the flag: its values from its register inputs' preimages in ``rel``
    (None: its every value)."""
    v = S.values(op)
    axes = v.outs.get(NAMES[i])
    out = []
    for w in (0, 1):
        if not rel & PRE[f][w][0]:
            out.append(0)
            continue
        ins = list(sets)
        for k, a in enumerate(v.inputs):
            if axes and a in IX and a in axes:
                ins[k] = pre(rel, f, IX[a], w)
        ins = tuple(ins)
        out.append(None if ins == sets else S.image(op, ins)[0][NAMES[i]])
    return out


def _informative(rel, before, f, q):
    """Whether register ``q``'s preimages of flag ``f`` in ``rel`` are not just its values
    ``before[q]``."""
    r = before[q]
    return any(pre(rel, f, q, w) not in (0, r) for w in (0, 1))


@lru_cache(maxsize=1 << 14)
def _related(op, rel, before, regs, sets):
    """The preimages after opcode ``op`` from preimages ``rel``, the registers ``before`` it
    and ``regs`` after it, its inputs' value ``sets``."""
    _, packed, spread, keep = _image(op, sets)
    _, others, written = _shape(op)
    new = (rel & keep) | packed
    for i in range(3):
        if spread[i]:
            new |= regs[i] * spread[i]
    if written and others:
        fl = possible(rel)
        for f in others:
            for i, qs in written:
                new &= KEEP_REG[f][i]
                if not any(_informative(rel, before, f, q) for q in qs):
                    new |= regs[i] * SPREAD_FLAG[f][i][fl[f]]
                    continue
                for w, g in enumerate(_carried(rel, op, sets, i, f)):
                    new |= (regs[i] if g is None else g & regs[i]) << AT[f][i][w]
    return new


def _flags(s, o, regs, sets):
    """``(rel, fsrc)``: the preimages and flag compares after :class:`_Op` ``o``, ``regs`` the
    registers after it, from its inputs' value ``sets``."""
    flags = _shape(o.op)[0]
    fsrc = s.fsrc
    if flags and (o.r.value == "compare" or any(fsrc[f] is not None for f in flags)):
        cmp = (o.pc, o.r.arg, o.opd) if o.r.value == "compare" and o.r.mode == "imm" else None
        fsrc = tuple(cmp if f in flags else x for f, x in enumerate(fsrc))
    return _related(o.op, s.rel, s.regs, regs, sets), fsrc


def _registers(s, o, code):
    """The state after :class:`_Op` ``o`` from state ``s`` but its stack and memory, and the
    values of its outputs."""
    d = s.d if code.decimal else 1
    sets = _sets(s, o, d)
    got = _image(o.op, sets)
    outs = got[0]
    written = _shape(o.op)[2]
    regs, why, src = list(s.regs), list(s.why), s.src
    for i, _ in written:
        regs[i] = outs[NAMES[i]]
        why[i] = EMPTY if regs[i] == FULL else _whys(s, o, regs[i], NAMES[i])
        if any(src):
            src = tuple(None if j == i or (x and x[0] == i) else x for j, x in enumerate(src))
    rel, fsrc = _flags(s, o, tuple(regs), sets)
    if code.decimal and "D" in outs:
        d = outs["D"]
    out = State(tuple(regs), tuple(why), rel, d, fsrc, s.stack, s.mem, src)
    if o.r.value in ("load", "lax") and o.pc in code.memory.rows:
        for i, _ in written:
            out = out.loaded(i, INDEXED[o.r.mode], o.pc)
    elif o.r.value == "move":
        a, b = IX[o.r.arg[0]], IX[o.r.arg[1]]
        if s.src[a] and s.src[a][0] != b:
            out = out.loaded(b, *s.src[a])
    return out, outs


def _stack(s, o, outs):
    """The stack after :class:`_Op` ``o``: a push its stored byte, a pull one item fewer, a
    stack pointer set unknown."""
    if o.r.stack == "push":
        if o.v.outs.get("S") is None:
            return STACK.push(s.stack, TOPREG)
        why = s.why[0] if o.v.slots["S"] == ("in", "A") else frozenset()
        return STACK.push(s.stack, REG.of(outs["S"], why))
    if o.r.stack == "pull":
        return s.stack[:-1] if s.stack else None
    if o.r.value == "sp":
        return None
    return s.stack


def _memory(s, o, mem, stored):
    """The bytes of constant addresses known after :class:`_Op` ``o``, ``stored`` the byte it
    stores (``(bytes, why)``, None where unmodelled)."""
    r, opd = o.r, o.opd
    if not r.stores:
        return s.mem
    if r.mode in ("abs", "zp") and opd is not None:
        out = dict(s.mem)
        out.pop(opd, None)
        if stored is not None and mem.held(opd) and stored[0] != FULL:
            out[opd] = stored
        return out
    if r.mode in INDEXED and opd is not None and not r.wild:
        if not s.mem:
            return s.mem
        wrap = 0xFF if r.mode in ("zpx", "zpy") else 0xFFFF
        hit = {(opd + v) & wrap for v in BYTES.values(s.regs[INDEXED[r.mode]])}
        return {a: x for a, x in s.mem.items() if a not in hit}
    return {}


def apply(s, pc, form, code):
    """The state after the instruction at ``pc`` of ``form`` from state ``s`` in ``code``."""
    if form[0] == "?":
        return top(None, code.unknown_d)._replace(mem={})
    r = of(form[0], form[1])
    if r.ctrl[0] == "rti":
        rel = unrelated(s.regs, (BOTH,) * 4)
        return s._replace(rel=rel, d=code.unknown_d, fsrc=(None,) * 4)
    op = S.opcode(form[0], form[1])
    v = S.values(op)
    if not v.outs and not r.stores:
        return s
    o = _Op(pc, r, v, op, form[2], _operand(s, form, v, code.memory, pc))
    out, outs = _registers(s, o, code)
    stored = None
    if v.outs.get("S") is not None:
        stored = (outs["S"], _whys(s, o, outs["S"], "S"))
    return out._replace(stack=_stack(s, o, outs), mem=_memory(s, o, code.memory, stored))


def _why(s, f, pc, r, on):
    """The reason a branch ``r`` at ``pc`` on flag ``f`` refines registers ``on``."""
    src = s.fsrc[f]
    if src is not None and src[2] is not None:
        return f"${src[0]:04X} compares {src[1]} with #${src[2]:02X}, ${pc:04X} {r.mn}"
    return f"${pc:04X} {r.mn} on {''.join(NAMES[i] for i in on)}"


def refine(s, pc, r, taken, rows=None):
    """State ``s`` on the edge of branch role ``r`` at ``pc`` that is ``taken`` (or not), None
    where no value takes it: each register keeps its preimage of the flag's value there; a
    register a table of ``rows`` filled keeps its index register to the indexes whose entries
    take the edge."""
    flag = FLAGS.get(r.ctrl[1]) if r.ctrl[0] == "br" else None
    if flag is None:
        return s
    f = BRANCH.index(flag)
    want = r.ctrl[2] if taken else 1 - r.ctrl[2]
    if not s.rel & PRE[f][want][0]:
        return None
    before = s.regs
    per = [(pre(s.rel, f, i, 0), pre(s.rel, f, i, 1)) for i in range(3)]
    on = [i for i in range(3) if per[i][0] != before[i] or per[i][1] != before[i]]
    if not on:
        return s._replace(rel=s.rel & KEEP_VALUE[f][want])
    why = _why(s, f, pc, r, on)
    for i in on:
        v = per[i][want]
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
    rel = s.rel & KEEP_VALUE[f][want]
    if s.regs != before:
        rel = _consistent(rel & sum(x * k for x, k in zip(s.regs, SPREAD)))
    return s._replace(rel=rel)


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
    """Calls by summary: a callee starts from its callers' states with an empty stack; a call
    returns the callee's registers its ``maydef`` holds, the caller's others, and the callee's
    flags, each preimage of a register the callee keeps within the caller's values."""

    def leave(s, e, f):
        may = code.graph.maydef.get(f, (0, 1, 2))
        regs = tuple(e.regs[i] if i in may else s.regs[i] for i in range(3))
        why = tuple(e.why[i] if i in may else s.why[i] for i in range(3))
        rel = e.rel & sum(x * k for x, k in zip(regs, SPREAD))
        return State(regs, why, _consistent(rel), e.d, e.fsrc, s.stack, e.mem)

    return Summaries(
        enter=lambda s: s._replace(stack=()),
        leave=leave,
        unknown=lambda s: top(s.stack, code.unknown_d),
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
        orphans=top(None, code.unknown_d),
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


def of_facts(P):
    """:class:`Code` of the value flow of the certified runs
    :class:`deity_informant.extents.Program` ``P``: its graph ``P.graph`` with its calls
    (:meth:`.flow.graph.Graph.called`), each memory operand its values in the runs."""
    return Code(P.graph.called(), oracles.Facts(P))

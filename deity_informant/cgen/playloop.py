"""Play as the body of an endless loop, its calls the iterations: what a call does to its state.

:func:`present` makes the loop in LLVM IR and every state byte a value its head takes, so what
the way back passes for it is what one call makes of it; :func:`steps` reads that off. The view
is a copy: the C is printed from none of it.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property

import numpy as np

from . import llvmopt, mlir

SID = range(0xD400, 0xD419)
#: The registers' names by offset from a voice's first, then from the chip's.
REGISTERS = dict(enumerate(("freq_lo", "freq_hi", "pw_lo", "pw_hi", "ctrl", "ad", "sr"))) | {
    21: "cutoff_lo",
    22: "cutoff_hi",
    23: "res_filt",
    24: "mode_vol",
}
#: What an array of a role is called where that is not the role.
KINDS = {"cursor": "pos", "accumulator": "acc"}
#: LLVM's integer comparisons by number, of unsigned values; no carry is a signed one.
PREDICATES = {
    0: np.equal,
    1: np.not_equal,
    6: np.less,
    7: np.less_equal,
    8: np.greater,
    9: np.greater_equal,
}
#: Inline every call and unroll the loops over the voices.
FLATTEN = (
    "always-inline,globaldce,function(instcombine<no-verify-fixpoint>,loop-simplify,"
    "loop(loop-rotate,indvars),loop-unroll<full-unroll-max=8;O3>,"
    "instcombine<no-verify-fixpoint>,simplifycfg)"
)
#: Make the state bytes values of the loop.
PROMOTE = (
    "function(mem2reg,instcombine<no-verify-fixpoint>,gvn,simplifycfg,"
    "instcombine<no-verify-fixpoint>,loop-simplify)"
)
#: The instructions a loop LLVM unrolls may come to.
UNROLLED = 100000
_AT = r"getelementptr [\w ]*\(i8, ptr @M, i64 (\d+)\)"
_STORE = re.compile(r"^  store i8 \S+, ptr %(?!cell\.).*$", re.M)
_CELL = re.compile(rf"(?:= load i8|store i8 \S+), ptr {_AT}")
_LINE = re.compile(r"^(!\d+) = (?:distinct )?!DILocation\(line: (\d+),", re.M)
_MAIN = re.compile(r"^define void @cgen\.main\(\).*\{\n(?:[\w.]+:.*\n)?", re.M)


@dataclass
class Cell:
    """What calls do to one state byte.

    ``steps`` are the constants added, ``rates`` the signs of variable amounts added,
    ``carries`` those of a carry alone, ``flips`` and ``sets`` the constants exclusive-ored and
    stored; ``reads``: a read's address takes it; ``regs``: the SID registers it reaches;
    ``lows``: the state bytes whose step's carry moves it, it the high byte of their word;
    ``tests``: a comparison that is no such carry moves it."""

    steps: set = field(default_factory=set)
    rates: set = field(default_factory=set)
    carries: set = field(default_factory=set)
    flips: set = field(default_factory=set)
    sets: set = field(default_factory=set)
    loads: bool = False
    reads: bool = False
    regs: set = field(default_factory=set)
    lows: set = field(default_factory=set)
    tests: bool = False

    @property
    def role(self):
        """What the byte is by how it moves: ``cursor`` where a read goes through what
        constants step, ``sweep`` where a variable amount moves it both ways."""
        ways = {k > 0 for k in self.steps | self.rates | self.carries}
        if self.rates or self.carries:
            return "sweep" if len(ways) == 2 else "accumulator"
        if self.steps:
            return "cursor" if self.reads else "counter"
        return "flag" if self.flips else "latch"


def present(text, entry, spans, prefix):
    """The LLVM IR ``text`` of a lift as one loop calling ``entry``; None where a call is left.

    ``spans`` gives by location number the interval of an access's address: a byte a store at
    no constant address may reach stays in memory. A byte made a value may be the index that
    lets another loop unroll, so both are done until no more bytes are found."""

    def opt(passes, text):
        argv = ["opt", "-S", f"-passes={passes}", f"-unroll-threshold={UNROLLED}"]
        return mlir.run(prefix, argv, text)

    ret, args = re.search(
        rf"^define (?:internal )?(.*?) @{re.escape(entry)}\((.*?)\)", text, re.M
    ).groups()
    args = ", ".join(f"{a.split()[0]} 0" for a in args.split(",") if a.strip())
    text = re.sub(r"(?m)^define (?!internal)", "define internal ", text)
    text = re.sub(r"(?m)^(define .*\))(?= .*\{$)", r"\1 alwaysinline", text)
    text = re.sub(r"(?m)^(attributes #\d+ = \{.*)\bnoinline\b", r"\1nounwind", text)
    text += (
        "\ndefine void @cgen.main() {\n  br label %call\ncall:\n"
        f"  call {ret} @{entry}({args})\n  br label %call\n}}\n"
    )
    text, done = opt(FLATTEN, text), set()
    if len(re.findall(r"(?m)^define ", text)) != 1:
        return None
    while cells := _promotable(text, spans) - done:
        inits = []
        for a in sorted(cells):
            text = re.sub(rf"getelementptr [\w ]*\(i8, ptr @M, i64 {a}\)", f"%cell.{a}", text)
            inits += [
                f"  %cell.{a} = alloca i8\n  %init.{a} = call i8 @cell.{a}()\n",
                f"  store i8 %init.{a}, ptr %cell.{a}\n",
            ]
        text = _MAIN.sub(lambda m, new="".join(inits): m[0] + new, text)
        text += "".join(f"declare i8 @cell.{a}() memory(none)\n" for a in sorted(cells))
        text, done = opt(FLATTEN, opt(PROMOTE, text)), done | cells
    return opt(PROMOTE, text)


def _promotable(text, spans):
    """The bytes accesses at constant addresses reach that no other store may (``spans``)."""
    lines, free = dict(_LINE.findall(text)), {int(a) for a in _CELL.findall(text)}
    for m in _STORE.finditer(text):
        at = re.search(r"!dbg (!\d+)", m[0])
        lo, hi = spans.get(int(lines.get(at[1], 0)) if at else 0, (0, 0xFFFF))
        free -= {a for a in free if lo <= a <= hi}
    return free


class _Loop:
    """The loop of :func:`present`'s module, imported."""

    def __init__(self, text):
        top = mlir.parse(text)
        fns = [f for f in top.regions[0][0].ops if f.name == "llvm.func"]
        self.blocks = next(f for f in fns if f.prop("sym_name") == "cgen.main").regions[0]
        self.defs = {r: o for b in self.blocks for o in b.ops for r in o.res}
        self.passed, by_name = {}, {b.name: b for b in self.blocks}
        for b in self.blocks:
            for name, values in self.edges(b.ops[-1]):
                for (a, _), v in zip(by_name[name].args, values):
                    self.passed.setdefault(a, []).append(v)

    @staticmethod
    def edges(term):
        """``[(successor, values passed)]`` of an ``llvm`` terminator."""
        if term.name == "llvm.br":
            return [(term.succs[0], term.args)]
        sizes = term.ints("operandSegmentSizes") if term.succs else []
        if term.name == "llvm.switch":
            sizes = [*sizes[:2], *term.ints("case_operand_segments")]
        out, i = [], sizes[0] if sizes else 0
        for name, n in zip(term.succs, sizes[1:]):
            out.append((name, term.args[i : i + n]))
            i += n
        return out

    def callee(self, v):
        """The function whose result ``v`` is, or ""."""
        d = self.defs.get(v)
        return (d.prop("callee") or "").strip('@"') if d and d.name == "llvm.call" else ""

    @cached_property
    def cells(self):
        """``{value of the loop's head: address}`` of the state bytes."""
        named = ((a, self.callee(v)) for a, ways in self.passed.items() for v in ways)
        return {a: int(name[5:]) for a, name in named if name.startswith("cell.")}

    def const(self, v):
        """The constant ``v`` is, or None."""
        d = self.defs.get(v)
        return d.int_prop("value") if d and d.name == "llvm.mlir.constant" else None

    def walk(self, v, through):
        """The values ``v`` leads back to: what blocks pass on for it and, of an operation,
        the operands ``through`` gives; those with neither, and the state bytes."""
        seen, todo, out = set(), [v], []
        while todo:
            v = todo.pop()
            if v in seen:
                continue
            seen.add(v)
            d, more = self.defs.get(v), ()
            if v in self.passed and v not in self.cells:
                more = self.passed[v]
            elif d is not None:
                more = through(d)
            todo += more
            if not more:
                out.append(v)
        return out

    def ends(self, v):
        """The values ``v`` may be, through choices and changes of width."""
        choice = {"llvm.select": 1, "llvm.freeze": 0, "llvm.zext": 0, "llvm.trunc": 0}
        return self.walk(v, lambda d: d.args[choice[d.name] :] if d.name in choice else ())

    def makes(self, v):
        """The state bytes ``v`` is computed from, with no read or comparison between."""

        def through(d):
            if d.name in ("llvm.load", "llvm.call", "llvm.icmp"):
                return ()
            return d.args[1:] if d.name == "llvm.select" else d.args

        return self.cells.keys() & self.walk(v, through)

    def terms(self, v, sign=1):
        """``[(value, sign)]`` summing to ``v``."""
        d = self.defs.get(v)
        if d and (d.name in ("llvm.add", "llvm.sub") or "isDisjoint" in d.props):
            a, b = d.args
            return self.terms(a, sign) + self.terms(b, -sign if d.name == "llvm.sub" else sign)
        return [(v, sign)]

    def truth(self, v):
        """The truth value ``v`` widens."""
        while (d := self.defs.get(v)) and d.name in ("llvm.zext", "llvm.sext"):
            v = d.args[0]
        return v

    def base(self, address):
        """The constant ``address`` adds to an index, itself where it is one."""
        k = [s * self.const(x) for x, s in self.terms(address) if self.const(x) is not None]
        return sum(k) & 0xFFFF

    def lows(self, v, head):
        """The state bytes but ``head`` with a step whose carry or borrow the truth value ``v``
        is: it compares the step's sum with a term of it, or two terms, or for a constant
        step is the carry of each of the byte's 256 values."""
        d = self.defs.get(v)
        if d is None or d.name != "llvm.icmp" or d.int_prop("predicate") not in PREDICATES:
            return set()
        sides = [set(self.ends(a)) for a in d.args]
        out = set()
        for low, a in self.cells.items():
            for new in {x for v in self.passed[low] for x in self.ends(v)} if low != head else ():
                terms = {x: s for t, s in self.terms(new) for x in self.ends(t)}
                if len(terms) != 2 or terms.get(low) != 1:
                    continue
                k = next(self.const(t) for t in terms if t != low)
                if k is None:
                    if all(s & ({new} | terms.keys()) for s in sides):
                        out.add(a)
                elif self.carries(d, sides, low, new, k):
                    out.add(a)
        return out

    def carries(self, compare, sides, low, new, k):
        """Whether ``compare`` of the ``sides`` is the carry, or its absence, of the byte
        ``low`` plus the constant ``k``, ``new``, whichever byte ``low`` is."""
        byte = np.arange(256)
        k &= 255
        at = []
        for side in sides:
            c = [self.const(x) for x in side]
            if low in side or new in side:
                at.append(byte if low in side else byte + k & 255)
            elif None not in c and len(c) == 1:
                at.append(np.full(256, c[0] & 255))
            else:
                return False
        got = PREDICATES[compare.int_prop("predicate")](*at)
        return any((got == (byte + k > 255)).all() for got in (got, ~got))

    def update(self, cell, head, v):
        """Add to ``cell`` what passing ``v`` back for the state byte ``head`` does to it."""
        d, k = self.defs.get(v), self.const(v)
        if v == head:
            return
        if k is not None:
            cell.sets.add(k & 255)
            return
        if d and d.name == "llvm.xor" and head in self.ends(d.args[0]):
            if (k := self.const(d.args[1])) is not None:
                cell.flips.add(k & 255)
                return
        terms = self.terms(v)
        own = [t for t in terms if t[1] > 0 and head in self.ends(t[0])]
        if len(terms) < 2 or len(own) != 1:
            cell.loads = True
            return
        ways, amounts = {0}, set()
        for x, sign in (t for t in terms if t is not own[0]):
            d, k = self.defs.get(x), self.const(x)
            if k is not None:
                ways = {w + sign * k for w in ways}
            elif d is not None and tuple(d.types[0]) == ("i1",):
                bit = -sign if d.name == "llvm.sext" else sign
                ways |= {w + bit for w in ways}
                lows = self.lows(self.truth(x), head)
                cell.lows |= lows
                cell.tests |= not lows
            else:
                amounts.add(sign)
        ways = {(w + 128 & 255) - 128 for w in ways}
        if amounts:
            cell.rates |= amounts
        elif len(ways) > 1:
            cell.carries |= {1 if w > 0 else -1 for w in ways if w}
        else:
            cell.steps |= ways


def steps(text):
    """``{address: Cell}`` of the state bytes of :func:`present`'s module, imported ``text``."""
    loop = _Loop(text)
    out = {a: Cell() for a in loop.cells.values()}
    for head, a in loop.cells.items():
        for v in loop.passed[head]:
            for end in loop.ends(v) if not loop.callee(v).startswith("cell.") else ():
                loop.update(out[a], head, end)
    for o in (o for b in loop.blocks for o in b.ops if o.name in ("llvm.load", "llvm.call")):
        callee = (o.prop("callee") or "").strip('@"') if o.name == "llvm.call" else ""
        if o.name == "llvm.load" or callee.startswith("__ld."):
            for c in loop.makes(o.args[0]):
                out[loop.cells[c]].reads = True
        elif callee.startswith("io_write") and (reg := loop.base(o.args[0])) in SID:
            for c in loop.makes(o.args[1]):
                out[loop.cells[c]].regs.add(reg)
    return out


def analyse(text, entry, spans, prefix):
    """:func:`steps` of :func:`present`; empty where play does not flatten to one loop."""
    text = present(text, entry, spans, prefix)
    if text is None:
        return {}
    argv = ["mlir-translate", "--import-llvm", *mlir.PRINT]
    return steps(llvmopt.unscoped(mlir.run(prefix, argv, text)))


def kind(cell):
    """What an array is called after its first byte ``cell``: a value moved on its way to a
    SID register after the register, else its role; ``array`` where nothing is known of it."""
    if cell is None or cell.role == "latch":
        return "array"
    regs = {REGISTERS[r - SID[0] if r >= SID[21] else (r - SID[0]) % 7] for r in cell.regs}
    if cell.role in ("sweep", "accumulator") and len(regs) == 1:
        return regs.pop()
    return KINDS.get(cell.role, cell.role)


def info(cells):
    """``info["state_moves"]``: how many state bytes have each role, and per address its role
    and what :class:`Cell` holds of it."""
    rows = {
        a: {"role": c.role}
        | {k: sorted(v) if isinstance(v, set) else v for k, v in vars(c).items() if v}
        for a, c in sorted(cells.items())
    }
    roles = Counter(r["role"] for r in rows.values())
    return {"roles": dict(sorted(roles.items())), "cells": rows}

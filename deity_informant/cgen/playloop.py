"""Play as the body of an endless loop, its calls the iterations: what a call does to its state.

In the loop :func:`llvmopt.endless` shows, every state byte is a value its head takes, so what
the way back passes for it is what one call makes of it; :func:`steps` reads that off.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from . import mlir
from .carries import SUMS
from .llvmopt import CELL, endless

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


class _Loop(mlir.Values):
    """The loop of the blocks :func:`llvmopt.endless` gives."""

    def __init__(self, blocks):
        super().__init__(blocks)
        self.passed = {a: [o.args[i] for o, i, _ in ways] for a, ways in self.arg_src.items()}
        starts = ((a, self.callee(self.defs.get(v))) for a, vs in self.passed.items() for v in vs)
        #: ``{value of the loop's head: address}`` of the state bytes.
        self.cells = {a: int(c[len(CELL) :]) for a, c in starts if c.startswith(CELL)}

    @staticmethod
    def callee(d):
        """The function operation ``d`` calls, or ""."""
        return (d.prop("callee") or "").strip('@"') if d and d.name == "llvm.call" else ""

    def back(self, v, through):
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
        choice = {"arith.select": 1, "llvm.freeze": 0, "arith.extui": 0, "arith.trunci": 0}
        return self.back(v, lambda d: d.args[choice[d.name] :] if d.name in choice else ())

    def makes(self, v):
        """The state bytes ``v`` is computed from, with no read or comparison between."""

        def through(d):
            if d.name in ("llvm.load", "llvm.call", "arith.cmpi"):
                return ()
            return d.args[1:] if d.name == "arith.select" else d.args

        return self.cells.keys() & self.back(v, through)

    def terms(self, v, sign=1):
        """``[(value, sign)]`` summing to ``v``."""
        if d := self.defining(v, *SUMS):
            a, b = d.args
            return self.terms(a, sign) + self.terms(b, -sign if d.name == SUMS[1] else sign)
        return [(v, sign)]

    def truth(self, v):
        """The truth value ``v`` widens."""
        while d := self.defining(v, "arith.extui", "arith.extsi"):
            v = d.args[0]
        return v

    def base(self, address):
        """The constant ``address`` adds to an index, itself where it is one."""
        k = [s * self.const_of(x) for x, s in self.terms(address) if self.const_of(x) is not None]
        return sum(k) & 0xFFFF

    def lows(self, v, head):
        """The state bytes but ``head`` with a step whose carry or borrow the truth value ``v``
        is: it compares the step's sum with a term of it, or two terms, or for a constant
        step is the carry of each of the byte's 256 values."""
        d = self.defining(v, "arith.cmpi")
        if d is None or d.int_prop("predicate") not in PREDICATES:
            return set()
        sides = [set(self.ends(a)) for a in d.args]
        out = set()
        for low, a in self.cells.items():
            for new in {x for v in self.passed[low] for x in self.ends(v)} if low != head else ():
                terms = {x: s for t, s in self.terms(new) for x in self.ends(t)}
                if len(terms) != 2 or terms.get(low) != 1:
                    continue
                k = next(self.const_of(t) for t in terms if t != low)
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
            c = [self.const_of(x) for x in side]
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
        d, k = self.defs.get(v), self.const_of(v)
        if v == head:
            return
        if k is not None:
            cell.sets.add(k & 255)
            return
        if d and d.name == "arith.xori" and head in self.ends(d.args[0]):
            if (k := self.const_of(d.args[1])) is not None:
                cell.flips.add(k & 255)
                return
        terms = self.terms(v)
        own = [t for t in terms if t[1] > 0 and head in self.ends(t[0])]
        if len(terms) < 2 or len(own) != 1:
            cell.loads = True
            return
        ways, amounts = {0}, set()
        for x, sign in (t for t in terms if t is not own[0]):
            d, k = self.defs.get(x), self.const_of(x)
            if k is not None:
                ways = {w + sign * k for w in ways}
            elif d is not None and tuple(d.types[0]) == ("i1",):
                bit = -sign if d.name == "arith.extsi" else sign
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


def steps(loop):
    """``{address: Cell}`` of the state bytes of the :class:`_Loop` ``loop``."""
    out = {a: Cell() for a in loop.cells.values()}
    for head, a in loop.cells.items():
        for v in loop.passed[head]:
            started = loop.callee(loop.defs.get(v)).startswith(CELL)
            for end in () if started else loop.ends(v):
                loop.update(out[a], head, end)
    for o in loop.walk():
        callee = loop.callee(o)
        if o.name == "llvm.load" or callee.startswith("__ld."):
            for c in loop.makes(o.args[0]):
                out[loop.cells[c]].reads = True
        elif callee.startswith("io_write") and (reg := loop.base(o.args[0])) in SID:
            for c in loop.makes(o.args[1]):
                out[loop.cells[c]].regs.add(reg)
    return out


def analyse(text, entry, reach, prefix):
    """:func:`steps` of the loop calling ``entry`` of LLVM IR ``text``
    (:func:`llvmopt.endless`); empty where it does not flatten to one."""
    blocks = endless(text, entry, reach, prefix)
    return {} if blocks is None else steps(_Loop(blocks))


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

"""Play as the body of an endless loop, its calls the iterations: what a call does to its state.

In the loop :func:`llvmopt.endless` shows, every state byte is a value its head takes, so what
the way back passes for it is what one call makes of it; :func:`steps` reads that off.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from itertools import product

from . import mlir
from .arithmetic import Forms
from .carries import carries, is_truth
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


@dataclass
class Cell:
    """What calls do to one state byte.

    ``steps`` are the constants added, on every call or on a condition, ``rates`` the signs of
    variable amounts added, ``carries`` those of a carry alone, ``flips`` and ``sets`` the
    constants exclusive-ored and stored; ``reads``: a read's address takes it; ``regs``: the
    SID registers it reaches;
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
        self.forms = Forms(self)
        #: The sums a call makes a state byte that add to the byte itself.
        self.sums = {
            a: {
                s
                for v in self.passed[a]
                for x in self.ends(v)
                for s in self.ways([(x, 1)])
                if (a, 1) in s[0] and s != self.forms.of(a)
            }
            for a in self.cells
        }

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

    def ways(self, terms, k=0):
        """The sums ``terms`` and ``k`` may be, each term itself or a state byte it may be."""
        terms, k = self.forms.total(terms, k)
        ways = product(
            *([(x, n) for x in {v, *self.cells.keys() & self.ends(v)}] for v, n in terms)
        )
        return {self.forms.total(way, k) for way in ways}

    def base(self, address):
        """The constant ``address`` is or adds, last, to an index, or None."""
        d = self.defining(address, "arith.addi")
        k = self.const_of(d.args[1] if d else address)
        return None if k is None else k & 0xFFFF

    def lows(self, bit, head):
        """The state bytes but ``head`` one of whose sums has ``bit``, a truth value and
        whether it is inverted, as its carry."""
        sums = {w for s in carries(self, self.forms, [bit]) for w in self.ways(s.terms, s.k)}
        return {self.cells[low] for low, new in self.sums.items() if low != head and sums & new}

    def update(self, cell, head, v):
        """Add to ``cell`` what passing ``v`` back for the state byte ``head`` does to it."""
        d, (terms, k) = self.defs.get(v), self.forms.of(v)
        if v == head:
            return
        if not terms:
            cell.sets.add(k)
            return
        if d and d.name == "arith.xori" and head in self.ends(d.args[0]):
            if (flip := self.const_of(d.args[1])) is not None:
                cell.flips.add(flip & 255)
                return
        own = [t for t in terms if t[1] == 1 and head in self.ends(t[0])]
        if len(own) != 1 or len(terms) == 1 and not k:
            cell.loads = True
            return
        ways, rates, joined = {k}, set(), False
        for x, n in terms - set(own):
            if is_truth(self, x):
                ways |= {w + n for w in ways}
                lows = self.lows((x, False), head) | self.lows((x, True), head)
                cell.lows |= lows
                joined |= bool(lows)
                cell.tests |= not lows
            else:
                rates.add(-1 if n > 127 else 1)
        ways = {(w + 128 & 255) - 128 for w in ways}
        if rates:
            cell.rates |= rates
        elif joined:
            cell.carries |= {1 if w > 0 else -1 for w in ways if w}
        else:
            cell.steps |= ways - {0}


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

"""Which constants of the C are a layout's named values (docs/cgen.md, *Named values*).

A constant is one where the value it is compared with, or stored as, is proven to be a byte of a
table that holds them or the number the table was indexed by. :class:`Enums` answers per constant
as it is printed; the number stays in the C until :class:`layout.Names` spells the name.
"""

from __future__ import annotations

from collections import defaultdict

import numpy as np

from .printer import Unknown

BYTES = np.arange(256)
#: Why a name is not used.
APART = "what the C tests for it is not of this enumeration on every path"
SHIFTED = "the C tests it after arithmetic"
UNTESTED = "the C neither tests nor stores a value proven to be it"


class Unproven(Exception):
    """A value comes from more than bytes the program loads."""


def tested(f, o):
    """``(value, constants)`` operation ``o`` of ``f`` compares for equality, or None."""
    if o.name == "cf.switch":
        top = (1 << f.width(o.args[0])) - 1
        return o.args[0], {v & top for *_, v in o.edges()[1:]}
    if o.name == "arith.cmpi" and o.int_prop("predicate") in (0, 1):
        k = f.const_of(o.args[1])
        return None if k is None else (o.args[0], {k & (1 << f.width(o.args[0])) - 1})
    return None


class Flow:
    """Where the values of module ``mod``'s functions, as they are now, are loaded."""

    def __init__(self, mod):
        self.mod, self.callers, self.memo = mod, defaultdict(list), {}
        for f in mod.funcs:
            for o in f.walk():
                if o.name == "func.call":
                    self.callers[o.prop("callee")[1:]].append((f, o))

    def data(self, f, o):
        """Whether load ``o`` reads its instruction's data: no byte of its operand but an
        immediate, nor of the pointer it goes through."""
        modes, (lo, hi) = self.mod.modes(o.pc) if o.pc else {""}, f.addr_iv(o)
        operand = o.pc and o.pc < lo and hi <= o.pc + 2 and modes != {"imm"}
        return bool(o.pc) and not operand and not (hi <= 0xFF and modes & {"indx", "indy", "ind"})

    def within(self, f, o, t):
        """Whether every address access ``o`` may take is table ``t``'s."""
        at = self.reached(f, o)
        return bool(at) and at <= set(t.places)

    def reached(self, f, o):
        """The addresses access ``o`` may take: a variable's or field's, the proven runs', those
        of the records it steps through, else its interval's; none where the runs' are another
        access's of the instruction."""
        kind, *at = f.promoted.get(id(o), ("",))
        if kind:
            return {at[0]} if kind == "s" else self._field(*at[:2])
        out, store = set(), o.name != "memref.load"
        for q, (lo, hi) in self.mod.copy_ivs(f, o):
            ran = self.mod.own_accesses(q, store) if self.mod.proof is not None and q else ()
            if any(not lo <= a <= hi for a in ran):
                return set()
            out |= set(ran)
        if out:
            return out
        steps = self.mod.records.access(f, o) if self.mod.records else None
        lo, hi = f.addr_iv(o)
        return set(steps[0] if steps else range(lo, hi + 1))

    def _field(self, s, d):
        """The addresses of field ``d`` of the state's struct ``s``."""
        return {(int(b) + d) & 0xFFFF for b in self.mod.state.structs[s][0]}

    @staticmethod
    def leaf(f, v):
        """``(u, values)``: the one byte ``u`` that value ``v`` is computed from and what ``v``
        is for each it may be; ``Unproven`` where there is no such byte."""
        leaves = f.free_values(v, set())
        u = next(iter(leaves), None)
        if len(leaves) != 1 or f.width(u) != 8:
            raise Unproven(v)
        try:
            return u, np.broadcast_to(f.evaluate(v, {u: BYTES}, {}), BYTES.shape)
        except Unknown as e:
            raise Unproven(v) from e

    def sources(self, f, v):
        """``[(function, load, values)]``: the loads byte ``v`` comes from through calls, joins and
        arithmetic, and what ``v`` is for each byte loaded; None where it has another source."""
        if (f.name, v) not in self.memo:
            try:
                self.memo[f.name, v] = self._sources(f, v)
            except Unproven:
                self.memo[f.name, v] = None
        return self.memo[f.name, v]

    def _sources(self, f, v):
        out, seen, todo = [], {}, [(f, v, BYTES)]
        while todo:
            f, v, to = todo.pop()
            d = f.defs.get(v)
            if d is not None and d.name == "arith.select":
                todo += [(f, x, to) for x in d.args[1:]]
                continue
            v, values = self.leaf(f, v)
            to = to[values & 0xFF]
            if (f.name, v) in seen:
                if (seen[f.name, v] != to).any():
                    raise Unproven(v)
                continue
            seen[f.name, v], d = to, f.defs.get(v)
            if d is not None and d.name == "memref.load" and self.data(f, d):
                out.append((f, d, to))
            else:
                todo += [(g, x, to) for g, x in self._passed(f, v, d)]
        return out

    def _passed(self, f, v, d):
        """``[(function, value)]`` that parameter, joined value or call result ``v``, which ``d``
        defines, takes."""
        params = [a for a, _ in f.blocks[0].args]
        if d is None and v not in params:
            got = [(f, o.args[i]) for o, i, _ in f.arg_src.get(v, ())]
        elif d is None:
            sites = self.callers[f.name] if f.private else ()
            got = [(g, o.args[params.index(v)]) for g, o in sites]
        else:
            g = self.mod.by_name.get(d.prop("callee")[1:]) if d.name == "func.call" else None
            ends = [o for o in g.walk() if o.name == "func.return"] if g else ()
            got = [(g, o.args[d.res.index(v)]) for o in ends]
        if not got:
            raise Unproven(v)
        return got


class Enums:
    """The named values of ``layout``'s tables in module ``mod``, taken before its functions are
    optimized: what a dispatch reads its target by is gone after.

    ``missed`` says why an ``(enum, value)`` met is on no constant."""

    def __init__(self, layout, mod):
        self.mod, self.missed = mod, {}
        self.holding = [t for t in layout.tables if t.values]
        self.flow, self.pcs = None, {}
        self.selects = self._selects([t for t in layout.tables if t.index])
        mod.forget()

    def _selects(self, tables):
        """``{pc: {table: {load pc: numbers}}}``: the tests of a value that has indexed a table
        on every path to them, and per byte its loads read the number that indexed it, -1 for
        none; a table all tests of the instruction are of."""
        found, flow = defaultdict(list), Flow(self.mod)
        for f in self.mod.funcs if tables else ():
            indexed = [
                x
                for o in f.walk()
                if o.name == "memref.load"
                for x in self._indexed(flow, f, o, tables)
            ]
            for o in f.walk():
                if o.pc and (test := tested(f, o)):
                    found[o.pc].append(self._numbered(flow, f, o, test[0], indexed))
        out = {}
        for pc, each in found.items():
            for t in set(each[0]).intersection(*each[1:]):
                numbers = {}
                for q, n in (x for one in each for x in one[t]):
                    numbers[q] = np.where(numbers.get(q, n) == n, n, -1)
                out.setdefault(pc, {})[t] = numbers
        return out

    @staticmethod
    def _indexed(flow, f, o, tables):
        """``[(load, table, byte, numbers)]``: ``o`` of ``f`` reads ``table`` by ``byte``."""
        out = []
        for t in tables:
            try:
                u, at = flow.leaf(f, f.address(o))
            except Unproven:
                continue
            if flow.data(f, o) and flow.within(f, o, t):
                n = (at - t.address + t.before) // t.stride
                out.append((o, t, u, np.where(np.isin(at, t.places), n, -1)))
        return out

    @staticmethod
    def _numbered(flow, f, o, v, indexed):
        """``{table: [(load pc, numbers)]}`` of value ``v`` that test ``o`` of ``f`` is of."""
        try:
            u, _ = flow.leaf(f, v)
        except Unproven:
            return {}
        got = {}
        for load, t, byte, numbers in indexed:
            if byte == u and f.after(load, o) and (from_ := flow.sources(f, u)):
                got[t] = [(x.pc, numbers[to]) for _, x, to in from_]
        return got

    def _at(self, f, x, k):
        """The instructions whose tests of ``f`` print as ``x == k``."""
        if f.name not in self.pcs:
            at = self.pcs[f.name] = defaultdict(set)
            for o in f.walk():
                if test := tested(f, o):
                    keys = [("e", test[0], c) for c in test[1]]
                    if o.name != "cf.switch":
                        keys = [f.lit_key(o.res[0])[0], *keys]
                    for key in keys:
                        at[key].add(o.pc)
        return self.pcs[f.name].get(("e", x, k), ())

    def tested(self, f, x, k):
        """The ``(enum, value)`` constant ``k`` is where the C tests value ``x`` of ``f`` for it,
        or None."""
        if f.width(x) != 8:
            return None
        self.flow = self.flow or Flow(self.mod)
        by = [self.selects.get(pc, {}) for pc in self._at(f, x, k)]
        by = {t: [one[t] for one in by] for t in set(by[0] if by else ()).intersection(*by[1:])}
        each = [self._called(*source, k, by) for source in self.flow.sources(f, x) or ()]
        return self._one(each)

    def _called(self, f, o, to, k, by):
        """The values of enumerations ``k`` is where it tests ``to`` of the byte ``o`` loads."""
        read, out = np.flatnonzero(to == k), set()
        for t in self.holding:
            if self.flow.within(f, o, t):
                if read.tolist() == [k]:
                    out |= {(t.values, k)}
                else:
                    for u in read.tolist():
                        self.missed.setdefault((t.values, u), SHIFTED)
        for t, facts in by.items():
            if len(read) and all(o.pc in n and (n[o.pc][read] == k).all() for n in facts):
                out.add((t.index, k))
        return {(e, k) for e, k in out if k in e.values}

    def stored(self, f, o, k):
        """The ``(enum, value)`` constant ``k`` is where store ``o`` of ``f`` writes it, or None."""
        self.flow = self.flow or Flow(self.mod)
        held = {(t.values, k) for t in self.holding if self.flow.within(f, o, t)}
        return self._one([{(e, k) for e, k in held if k in e.values}])

    def _one(self, each):
        """The one value every source in ``each`` gives, or None."""
        both = set().union(*each)
        if len(both) == 1 and all(each):
            return both.pop()
        self.missed |= dict.fromkeys(both, APART)
        return None

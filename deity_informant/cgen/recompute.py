"""Loads recomputed where they are used: a load of a fixed memory cell is printed at each use
instead of held in a variable when no operation that may write the cell
lies on any path from the load to a use (a forward dataflow over the function's blocks)."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict

from ..effects import propagate_writes
from .regions import union

CHECKS = ("@codechk", "@io_read")


def _summaries(functions):
    """Alternating start and exclusive end addresses of transitive write spans."""
    callers = defaultdict(set)
    writes = {}
    for name, f in functions.items():
        direct = set()
        for x in f.walk():
            if id(x) in f.dropped:
                continue
            if x.name == "func.call" and x.prop("callee") != "@io_write":
                callee = x.prop("callee")
                if callee[1:] in functions:
                    callers[callee[1:]].add(name)
                elif callee not in CHECKS:
                    direct.add((0, 65536))
            elif x.name in ("memref.store", "func.call"):
                p = f.promoted.get(id(x))
                if p is not None and p[0] == "s":
                    direct.add((p[1], p[1] + 1))
                else:
                    lo, hi = f.addr_iv(x)
                    direct.add((lo, hi + 1))
        writes[name] = frozenset(direct)
    return {
        name: tuple(v for span in union(runs) for v in span)
        for name, runs in propagate_writes(writes, callers).items()
    }


class Recompute:
    """The loads of printed function ``c`` (:class:`cfunc.CFunc`) to print at their uses."""

    def __init__(self, c):
        self.c, self.f, self.blocks = c, c.f, c.owned_blocks()
        self.points = self._points()

    def _inline(self, v):
        c, f = self.c, self.f
        return v in c.inline or (f.remat(v) and v not in c.names)

    def _tested(self, term):
        """The values terminator ``term`` reads: its operands and what its condition prints as
        read (:meth:`func.Func.tested`), the comparison itself held or not."""
        return [*term.args, *self.f.tested(term)]

    def _points(self):
        """``{value: [(block, index)]}``: where each value's printing is evaluated, through
        the values printed inline into others."""
        f, out = self.f, {}

        def reach(v, at, seen):
            if v in seen:
                return
            seen.add(v)
            out.setdefault(v, []).append(at)
            d = f.defs.get(v)
            if d is not None and self._inline(v):
                for a in f.reads(d):
                    reach(a, at, seen)

        for b in self.blocks:
            for i, o in enumerate(b.ops):
                term = i == len(b.ops) - 1
                if not term and (id(o) in f.dropped or not f.printed(o)):
                    continue
                if not term and f.pure(o) and all(self._inline(r) for r in o.res):
                    continue
                for a in self._tested(o) if term else f.reads(o):
                    reach(a, (b, i), set())
        return out

    def cell(self, o):
        """The cell load ``o`` reads, when it is one fixed, non-volatile byte: its address, or
        its promoted scalar; else None."""
        f, mod = self.f, self.c.mod
        if o.name != "memref.load" or id(o) in f.dropped or f.named(o) is not None:
            return None
        if id(o) in f.aware and mod.var_at:
            return None
        p = f.promoted.get(id(o))
        if p is not None:
            return ("s", p[1]) if p[0] == "s" else None
        k, rest = f.split(f.address(o))
        if rest is not None or self.c.target(o)[0] not in ("region", "held"):
            return None
        k &= 0xFFFF
        return None if mod.mem.vol[k] else k

    def writes(self, x, cell):
        """Whether operation ``x`` may write ``cell``."""
        f = self.f
        if id(x) in f.dropped:
            return False
        if x.name == "func.call":
            callee = x.prop("callee")
            if callee in CHECKS:
                return False
            if callee != "@io_write":
                mod = self.c.mod
                if mod.compact or callee[1:] not in mod.by_name:
                    return True
                if mod.write_spans is None:
                    mod.write_spans = _summaries(mod.by_name)
                addr = cell[1] if isinstance(cell, tuple) else cell
                return bool(bisect_right(mod.write_spans[callee[1:]], addr) % 2)
        elif x.name != "memref.store":
            return False
        p = f.promoted.get(id(x))
        if p is not None or isinstance(cell, tuple):
            return p is not None and p[0] == "s" and ("s", p[1]) == cell
        lo, hi = f.addr_iv(x)
        return lo <= cell <= hi

    def _clobbers(self, b, i, j, cell):
        return any(self.writes(x, cell) for x in b.ops[i:j])

    def clear(self, o, cell, uses=None):
        """Whether every use of load ``o``'s value, or each of ``uses`` (``[(block, index)]``),
        sees ``cell`` as ``o`` does."""
        f = self.f
        home, k = f.where[id(o)]
        remote = []
        for b, i in self.points.get(o.res[0], ()) if uses is None else uses:
            if b is not home:
                remote.append((b, i))
            elif i <= k or self._clobbers(home, k + 1, i, cell):
                return False
        if not remote:
            return True
        dirty = {home.name: self._clobbers(home, k + 1, len(home.ops), cell)}
        work = [home]
        entry = {}
        while work:
            b = work.pop()
            for s in b.ops[-1].succs:
                if s == home.name or s not in self.c.owned:
                    continue
                d = dirty[b.name]
                if entry.get(s) is None or (d and not entry[s]):
                    entry[s] = entry.get(s, False) or d
                    blk = f.block_of[s]
                    dirty[s] = entry[s] or self._clobbers(blk, 0, len(blk.ops), cell)
                    work.append(blk)
        return all(
            not entry.get(b.name, True) and not self._clobbers(b, 0, i, cell) for b, i in remote
        )

    def loads(self):
        """The values of the loads to recompute at each use."""
        out = set()
        for b in self.blocks:
            for o in b.ops[:-1]:
                v = o.res[0] if len(o.res) == 1 else None
                if v is None or v in self.c.inline or not self.c.uses.get(v):
                    continue
                if self.f.carry(v):
                    continue
                cell = self.cell(o)
                if cell is not None and self.clear(o, cell):
                    out.add(v)
        return out

"""Infer regular strides of SSA offsets for store liveness."""

from __future__ import annotations

from dataclasses import dataclass
from math import gcd

import numpy as np


@dataclass(frozen=True)
class Spaced:
    """An argument that is ``first`` more than a multiple of ``step``, modulo 256.

    ``values``: the ascending ones it takes, ``step`` apart, or None where a loop's end does
    not bound them (the step is then odd, so each still has one number). ``sources``: per
    source ``(argument, offset)``, what it passes being that much more than the argument
    (None: than 0)."""

    first: int
    step: int
    values: np.ndarray | None
    sources: tuple


class Records:
    """The evenly spaced arguments of the functions of module ``mod``.

    An index ``(w, base, k, unit)`` is the number ``(w - base) / k`` of the record byte ``w``
    selects, whose multiples by ``unit`` are whole for every value of ``w``."""

    def __init__(self, mod):
        self.mod, self.found = mod, {}

    def sources(self, f, v):
        """``[(function, op, operand, case)]`` of what passes argument ``v`` of ``f`` a value,
        or none where not all are known."""
        params = [a for a, _ in f.blocks[0].args]
        if v in params:
            i = params.index(v)
            return [(g, o, i, None) for g, o in self.mod.sites[f.name]] if f.private else []
        return [(f, o, i, case) for o, i, case in f.arg_src.get(v, ())]

    def spaced(self, f, v):
        """The :class:`Spaced` of byte argument ``v`` of ``f``, or None."""
        key = f.name, v
        if key not in self.found:
            self.found[key] = None
            if v not in f.defs and f.types.get(v) == "i8":
                self.found[key] = self._spaced(f, v)
        return self.found[key]

    def _spaced(self, f, v):
        seen, sources, back, firsts, steps = np.zeros(0x100, dtype=bool), [], [], [], []
        home, bounded = f.arg_block[v], True
        for g, o, i, case in self.sources(f, v):
            u, k = self._offset(g, o.args[i])
            own = (g.name, u) == (f.name, v)
            loop = o.name != "func.call" and f.dominates(home.name, o.parent.name)
            if loop:
                back.append((o, i, case))
                if not own:
                    return None
            if u is None:
                seen[k] = True
                firsts.append(k)
            elif own:
                steps.append(k)
                bounded &= loop or not k
            elif (got := self.spaced(g, u)) is None:
                return None
            else:
                firsts.append(got.first + k)
                steps.append(got.step)
                bounded &= got.values is not None and 0 <= got.values[0] + k
                bounded &= got.values is not None and got.values[-1] + k <= 0xFF
                if bounded:
                    seen[got.values + k] = True
            sources.append((u, k))
        if not firsts:
            return None
        vals = np.flatnonzero(seen) if bounded else None
        if bounded and back:
            vals = f.closure(v, back, seen)
        if vals is not None and len(vals) > 1 and len(gaps := set(np.diff(vals).tolist())) == 1:
            step, span = gaps.pop(), int(vals[-1] - vals[0])
            if all(k % step == 0 and span < 0x100 - abs(k) for u, k in sources if u == v):
                return Spaced(int(vals[0]), step, vals, tuple(sources))
        first = min(firsts)
        step = gcd(*steps, *(x - first for x in firsts))
        if (bounded and not back) or step < 3 or not step % 2:
            return None
        return Spaced(first, step, None, tuple(sources))

    @staticmethod
    def _offset(f, u):
        """``(argument, k)`` of byte ``u``: the value it is ``k`` more than, None of one
        value."""
        if f.iv(u)[0] == f.iv(u)[1]:
            return None, f.iv(u)[0]
        d = f.defining(u, "arith.addi", "arith.subi")
        k = f.const_of(d.args[1]) if d else None
        if k is None:
            return u, 0
        k = (k if d.name == "arith.addi" else -k) & 0xFF
        return d.args[0], k - (0x100 if k & 0x80 else 0)

    def access(self, f, o):
        """``(addresses, index)`` of access ``o`` of ``f`` at a constant plus a byte: an address
        for each value of the evenly spaced argument the byte is a constant more than, else
        the ascending ones the lift finds it takes, evenly spaced, where the byte has a
        number of that spacing (:meth:`index`); else None."""
        if (cw := f.byte_index(o)) is None:
            return None
        (c, w), top = cw, (1 << f.width(f.address(o))) - 1
        v, k = self._offset(f, w)
        got = None if v is None else self.spaced(f, v)
        if got is not None and got.values is not None:
            addrs = ((c + ((got.values + k) & 0xFF)) & top).tolist()
            return addrs, (w, got.first + k, got.step, 1)
        if o.name == "func.call" or o.pc in self.mod.copy_pcs.get(f.name, {}):
            return None
        runs = self.mod.fx(f.name).addr_sets.get((o.pc, o.name == "memref.store"))
        addrs = sorted({a for lo, hi in runs or () for a in range(lo, hi)})
        steps = set(np.diff(addrs).tolist())
        if len(steps) != 1 or not 0 <= addrs[0] - c <= addrs[-1] - c <= 0xFF or addrs[-1] > top:
            return None
        index = self.index(f, w, addrs[0] - c, steps.pop())
        return None if index is None else (addrs, index)

    def index(self, f, w, base, k, proven=False):
        """The index ``(w - base) / k`` of byte ``w`` where that is a number of the evenly
        spaced argument it is a constant more than, or its bits above some never set, or
        ``proven`` whole by the facts (what does not go into it is then divided); else None."""
        if proven or self._shift(f, w, base, k):
            return w, base, k, 1
        v = self.argument(f, (w, base, k, 1))
        return None if v is None else (w, base, k, k // self.spaced(f, v).step)

    @staticmethod
    def _shift(f, w, base, k):
        """The bits of byte ``w`` below ``k`` where it sets none, ``base`` a multiple; else 0."""
        shift = k.bit_length() - 1
        return shift if k == 1 << shift and not base % k and _zeros(f, w) >= shift else 0

    def argument(self, f, index):
        """The evenly spaced argument ``index`` goes by, or None."""
        w, base, k, _ = index
        v, off = self._offset(f, w)
        got = None if v is None else self.spaced(f, v)
        by = got is not None and not k % got.step and not (got.first + off - base) % got.step
        return v if by else None


def _zeros(f, v):
    """How many of the low bits of byte ``v`` its operations never set."""
    if (k := f.const_of(v)) is not None:
        return 8 if not k & 0xFF else (k & -k).bit_length() - 1
    d = f.defining(v, "arith.shli", "arith.addi", "arith.andi", "arith.ori")
    if d is None:
        return 0
    a, b = d.args
    if d.name == "arith.shli":
        return min(8, _zeros(f, a) + (f.const_of(b) or 0))
    both = _zeros(f, a), _zeros(f, b)
    return max(both) if d.name == "arith.andi" else min(both) + (a == b and d.name == "arith.addi")

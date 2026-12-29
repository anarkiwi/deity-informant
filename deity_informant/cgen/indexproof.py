"""Prove that consecutive offsets stay consecutive after unsigned conversion."""

from collections import defaultdict
from functools import cached_property

from pycparser import c_ast as c
from wayward_eagle.c import flow, query, ints

from . import cnodes as cn


def _offset(expr):
    if isinstance(expr, c.ID):
        return expr.name, 0
    if isinstance(expr, c.BinaryOp) and expr.op in ("+", "-"):
        if isinstance(expr.left, c.ID) and isinstance(expr.right, c.Constant):
            if term := ints.literal(expr.right, 16):
                return expr.left.name, term[0] if expr.op == "+" else -term[0]
    return None


def _zero_bits(value):
    """Bits cleared by an integer operation, preserved through unsigned assignment."""
    if isinstance(value, c.Constant) and (term := ints.literal(value, 16)):
        return ~term[0]
    if isinstance(value, c.BinaryOp) and isinstance(value.right, c.Constant):
        if term := ints.literal(value.right, 16):
            if value.op == "&":
                return ~term[0]
            if value.op == "<<" and 0 < term[0] < 16:
                return (1 << term[0]) - 1
    return 0


class Indices:
    """Known zero bits of unaliased unsigned indices at their uses."""

    def __init__(self, cfg, own):
        self.cfg = cfg
        self.own = own

    @cached_property
    def _facts(self):
        cfg = self.cfg
        gen = [0] * len(cfg.nodes)
        defs = defaultdict(int)
        zeros = {}
        for i in cfg.order:
            name, value = cn.definition(cfg.nodes[i])
            if name in self.own and (bits := _zero_bits(value)):
                gen[i] = 1 << i
                defs[name] |= gen[i]
                zeros[i] = bits
        kill = [0] * len(gen)
        for i in cfg.order:
            st = cfg.nodes[i]
            if st is not None:
                for name in query.writes(st) | {cn.definition(st)[0]}:
                    kill[i] |= defs.get(name, 0)
        into, _ = flow.solve(cfg, gen, kill, universe=sum(gen))
        return defs, zeros, into

    def zero_bits(self, vertex, name):
        """Mask from the assignment reaching this use on every path."""
        defs, zeros, into = self._facts
        bit = into[vertex] & defs.get(name, 0)
        return zeros[bit.bit_length() - 1] if bit else 0

    def adjacent(self, vertex, low_subscript, high_subscript):
        """Exclude the one residue where adding one would wrap the converted index."""
        typ = cn.cast_type(low_subscript)
        if typ not in ("uint8_t", "uint16_t") or cn.cast_type(high_subscript) != typ:
            return False
        low, high = _offset(low_subscript.expr), _offset(high_subscript.expr)
        if not low or not high or high != (low[0], low[1] + 1):
            return False
        wrap = -high[1] % (1 << cn.BITS[typ])
        return bool(wrap & self.zero_bits(vertex, low[0]))

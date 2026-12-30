"""Unsigned array indices, reaching definitions and conversion bounds."""

from collections import defaultdict
from functools import cached_property

from pycparser import c_ast as c
from wayward_eagle.c import flow, query, ints

from . import cnodes as cn, lookaside

BYTE = ints.Int(8, False)


def key(expr):
    """Normalize additive constants inside a conversion, preserving each cast."""
    typ = cn.cast_type(expr)
    if typ in ("uint8_t", "uint16_t"):
        base, delta = lookaside._offset(expr.expr)
        return typ, base, delta % (1 << cn.BITS[typ])
    if isinstance(expr, c.BinaryOp) and expr.op in ("+", "-"):
        if all(
            not isinstance(x, c.Constant)
            or (ints.literal(x, 16) or (None, None))[1] == ints.Int(16, True)
            for x in query.walk(expr)
        ):
            return lookaside._offset(expr)
    return cn.key(expr)


def _convert(low, high, typ):
    """Inclusive range after assignment or arithmetic conversion."""
    if typ.signed:
        return (low, high, typ) if typ.holds(low) and typ.holds(high) else None
    if low >> typ.bits != high >> typ.bits:
        return 0, (1 << typ.bits) - 1, typ
    return typ.wrap(low), typ.wrap(high), typ


def _binary(op, left, right, bits):
    a, b, x = left
    d, e, y = right
    if op in ("<<", ">>"):
        typ = ints.promoted(x, bits)
        if a < 0 or d != e or not 0 <= d < typ.bits:
            return None
        if op == "<<":
            return _convert(a << d, b << d, typ)
        return a >> d, b >> d, typ
    typ = ints.common(x, y, bits)
    a, b, _ = _convert(a, b, typ)
    d, e, _ = _convert(d, e, typ)
    if op == "+":
        return _convert(a + d, b + e, typ)
    if op == "-":
        return _convert(a - e, b - d, typ)
    if op == "&" and (a >= 0 or d >= 0):
        return 0, min(top for bottom, top in ((a, b), (d, e)) if bottom >= 0), typ
    return None


def offset(expr):
    """A variable and its signed constant displacement."""
    if isinstance(expr, c.ID):
        return expr.name, 0
    if isinstance(expr, c.BinaryOp) and expr.op in ("+", "-"):
        var, constant = expr.left, expr.right
        if expr.op == "+" and isinstance(var, c.Constant):
            var, constant = constant, var
        if isinstance(var, c.ID) and isinstance(constant, c.Constant):
            if term := ints.literal(constant, 16):
                return var.name, term[0] if expr.op == "+" else -term[0]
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
        self._limits = {}

    @cached_property
    def _facts(self):
        cfg = self.cfg
        gen = [0] * len(cfg.nodes)
        defs = defaultdict(int)
        values = {}
        for i in cfg.order:
            name, value = cn.definition(cfg.nodes[i])
            if name in self.own and value is not None:
                gen[i] = 1 << i
                defs[name] |= gen[i]
                values[i] = value
        kill = [0] * len(gen)
        for i in cfg.order:
            st = cfg.nodes[i]
            if st is not None:
                for name in query.writes(st) | {cn.definition(st)[0]}:
                    kill[i] |= defs.get(name, 0)
        into, _ = flow.solve(cfg, gen, kill, universe=sum(gen))
        return defs, values, into

    def source(self, vertex, name):
        """The must-reaching definition (vertex, value), or (-1, None)."""
        defs, values, into = self._facts
        bit = into[vertex] & defs.get(name, 0)
        i = bit.bit_length() - 1
        return i, values.get(i)

    def zero_bits(self, vertex, name):
        """Mask from the assignment reaching this use on every path."""
        return _zero_bits(self.source(vertex, name)[1])

    def even(self, vertex, expr):
        """Low bit cleared by a mask, shift or even displacement."""
        if cn.cast_type(expr) in ("uint8_t", "uint16_t"):
            return self.even(vertex, expr.expr)
        if pair := offset(expr):
            name, delta = pair
            return not delta % 2 and bool(self.zero_bits(vertex, name) & 1)
        return bool(_zero_bits(expr) & 1)

    def bounds(self, vertex, expr):
        """Inclusive bounds on both targets when own contains only byte locals."""
        ranges = [self._range(vertex, expr, bits) for bits in ints.MODELS]
        if not all(ranges):
            return None
        return min(x[0] for x in ranges), max(x[1] for x in ranges)

    def _range(self, vertex, expr, bits):
        if isinstance(expr, c.Constant) and (value := ints.literal(expr, bits)):
            return value[0], value[0], value[1]
        if isinstance(expr, c.ID) and expr.name in self.own:
            i, source = self.source(vertex, expr.name)
            if (i, bits) not in self._limits:
                low, high = 0, 255
                if source is not None and (got := self._range(i, source, bits)):
                    low, high, _ = _convert(*got[:2], BYTE)
                self._limits[i, bits] = low, min(high, 255 & ~_zero_bits(source)), BYTE
            return self._limits[i, bits]
        if (typ := cn.cast_type(expr)) in ("uint8_t", "uint16_t"):
            if got := self._range(vertex, expr.expr, bits):
                return _convert(*got[:2], ints.Int(cn.BITS[typ], False))
        if isinstance(expr, c.BinaryOp):
            left = self._range(vertex, expr.left, bits)
            right = self._range(vertex, expr.right, bits)
            if left and right:
                return _binary(expr.op, left, right, bits)
        return None

    def adjacent(self, vertex, low_subscript, high_subscript):
        """Exclude the one residue where adding one would wrap the converted index."""
        typ = cn.cast_type(low_subscript)
        if typ not in ("uint8_t", "uint16_t") or cn.cast_type(high_subscript) != typ:
            return False
        low, high = offset(low_subscript.expr), offset(high_subscript.expr)
        if not low or not high or high != (low[0], low[1] + 1):
            return False
        wrap = -high[1] % (1 << cn.BITS[typ])
        return bool(wrap & self.zero_bits(vertex, low[0]))

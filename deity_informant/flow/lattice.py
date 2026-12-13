"""Lattices the dataflow solver joins (docs/flow.md, *Lattices*).

A lattice is an object with ``bottom``, ``top``, ``join``, ``meet``, ``leq`` and ``widen``
over plain values: Python ints as bitsets, frozensets, tuples and dicts.
"""

from __future__ import annotations

import math
from typing import Protocol

import numpy as np

from .. import strided

__all__ = [
    "BYTES",
    "Bits",
    "ByteSet",
    "Flat",
    "Interval",
    "Lattice",
    "Map",
    "MustSet",
    "NOTHING",
    "Product",
    "Stack",
    "Tags",
    "Why",
    "gaps",
]


def gaps(values):
    """The gcd of the gaps between ascending ``values`` (1 for one or none)."""
    return math.gcd(*(b - a for a, b in zip(values, values[1:]))) or 1


class Lattice(Protocol):
    """A join semilattice with a meet, an order and a widening."""

    bottom: object
    top: object

    def join(self, a, b):
        """The least upper bound of ``a`` and ``b``."""

    def meet(self, a, b):
        """The greatest lower bound of ``a`` and ``b``."""

    def leq(self, a, b):
        """Whether ``a`` lies at or below ``b``."""

    def widen(self, a, b):
        """An upper bound of ``a`` and ``b`` that stops ascending chains."""


_NEITHER = object()


def _either(a, b, unit):
    """The other of ``a`` and ``b`` where one is ``unit``, an identity; else :data:`_NEITHER`."""
    if a is unit or b is unit:
        return b if a is unit else a
    return _NEITHER


class _Base:
    """Widening to top on any growth, for lattices of finite height."""

    top = None

    def widen(self, a, b):
        """``a`` where ``b`` adds nothing, else top."""
        return a if self.leq(b, a) else self.top  # pylint: disable=no-member


class Bits(_Base):
    """Sets of naturals as int bitsets: union joins."""

    bottom, top = 0, -1

    @staticmethod
    def join(a, b):
        """Union."""
        return a | b

    @staticmethod
    def meet(a, b):
        """Intersection."""
        return a & b

    @staticmethod
    def leq(a, b):
        """Inclusion."""
        return a & ~b == 0

    @staticmethod
    def members(b):
        """The positions of the set bits of ``b``, ascending."""
        out = []
        while b:
            low = b & -b
            out.append(low.bit_length() - 1)
            b ^= low
        return out


class ByteSet(Bits):
    """Sets of bytes as 256-bit ints, bit ``v`` holding byte ``v``."""

    top = (1 << 256) - 1
    V = np.arange(256)

    @staticmethod
    def one(v):
        """The set of byte ``v & $FF`` alone."""
        return 1 << (v & 0xFF)

    @classmethod
    def mask(cls, s):
        """The boolean mask of ``s`` over the 256 bytes."""
        b = np.frombuffer(s.to_bytes(32, "little"), dtype=np.uint8)
        return np.unpackbits(b, bitorder="little").astype(bool)

    @staticmethod
    def of(mask):
        """The set of a boolean mask over the 256 bytes."""
        packed = np.packbits(np.asarray(mask, bool), bitorder="little")
        return int.from_bytes(packed.tobytes(), "little")

    @classmethod
    def array(cls, s):
        """The bytes of ``s``, ascending, as an array."""
        return np.flatnonzero(cls.mask(s))

    @classmethod
    def values(cls, s):
        """The bytes of ``s``, ascending."""
        return tuple(cls.array(s).tolist())

    @classmethod
    def image(cls, s, lut):
        """The set of ``lut[v] & $FF`` over the bytes ``v`` of ``s``."""
        out = np.zeros(256, dtype=bool)
        out[np.asarray(lut)[cls.mask(s)] & 0xFF] = True
        return cls.of(out)

    @classmethod
    def pairs(cls, a, b, fn):
        """The set of ``fn(x, y) & $FF`` over the bytes ``x`` of ``a`` and ``y`` of ``b``."""
        out = np.zeros(256, dtype=bool)
        out[fn(cls.array(a)[:, None], cls.array(b)[None, :]) & 0xFF] = True
        return cls.of(out)

    @classmethod
    def roll(cls, s, d):
        """``s`` with every byte stepped by ``d`` (mod 256)."""
        d %= 256
        return ((s << d) | (s >> (256 - d))) & cls.top

    @classmethod
    def below(cls, n):
        """The bytes ``0 .. n``."""
        return (1 << (min(n, 255) + 1)) - 1

    @classmethod
    def stride(cls, s):
        """The gcd of the gaps between the bytes of ``s`` (1 for one or none)."""
        return gaps(cls.values(s))

    @staticmethod
    def high(s):
        """The greatest byte of ``s``, -1 for none."""
        return s.bit_length() - 1


BYTES = ByteSet()


class Interval(_Base):
    """Integer intervals ``(lo, hi)``, None empty, within ``[lo, hi]`` bounds."""

    bottom = None

    def __init__(self, lo=0, hi=255):
        self.top = (lo, hi)

    @staticmethod
    def join(a, b):
        """The hull."""
        got = _either(a, b, None)
        return (min(a[0], b[0]), max(a[1], b[1])) if got is _NEITHER else got

    @staticmethod
    def meet(a, b):
        """The intersection."""
        return None if a is None or b is None else strided.meet(a, b)

    @staticmethod
    def leq(a, b):
        """Containment."""
        return a is None or (b is not None and b[0] <= a[0] and a[1] <= b[1])

    def widen(self, a, b):
        """Each bound ``b`` moves past ``a``'s goes to its limit."""
        if a is None or b is None:
            return self.join(a, b)
        return (a[0] if b[0] >= a[0] else self.top[0], a[1] if b[1] <= a[1] else self.top[1])


class MustSet(_Base):
    """Sets that hold on every path: None (every element) at the bottom, intersection joins."""

    bottom, top = None, frozenset()

    @staticmethod
    def join(a, b):
        """Intersection."""
        got = _either(a, b, None)
        return a & b if got is _NEITHER else got

    @staticmethod
    def meet(a, b):
        """Union."""
        return None if a is None or b is None else a | b

    @staticmethod
    def leq(a, b):
        """Whether ``a`` holds at least what ``b`` holds."""
        return a is None or (b is not None and b <= a)


class Tags(_Base):
    """``{tag: why}``: union joins, each tag keeping its least why (whys order-comparable), so
    the join is order-independent."""

    bottom = {}

    @staticmethod
    def join(a, b):
        """``a`` with ``b``'s tags it lacks or holds for a lesser why."""
        out = None
        for t, w in b.items():
            if t not in a or w < a[t]:
                if out is None:
                    out = dict(a)
                out[t] = w
        return a if out is None else out

    @staticmethod
    def meet(a, b):
        """The tags of both, each with the greater why."""
        return {t: max(a[t], b[t]) for t in a.keys() & b.keys()}

    @staticmethod
    def leq(a, b):
        """Whether ``b`` has every tag of ``a``, each for a why no greater."""
        return all(t in b and b[t] <= w for t, w in a.items())


class _Nothing:  # pylint: disable=too-few-public-methods
    """The bottom of :class:`Flat` and :class:`Stack`: no value."""

    def __repr__(self):
        return "NOTHING"


NOTHING = _Nothing()


class Flat(_Base):
    """One value, None (any) at the top, :data:`NOTHING` at the bottom."""

    bottom, top = NOTHING, None

    @staticmethod
    def join(a, b):
        """``a`` where equal, the other where one is nothing, else None."""
        got = _either(a, b, NOTHING)
        return (a if a == b else None) if got is _NEITHER else got

    @staticmethod
    def meet(a, b):
        """``a`` where equal or ``b`` is any, ``b`` where ``a`` is any, else nothing."""
        if a == b or b is None:
            return a
        return b if a is None else NOTHING

    @staticmethod
    def leq(a, b):
        """Whether ``a`` is nothing, ``b`` any, or they are equal."""
        return a is NOTHING or b is None or a == b


class Why(_Base):
    """``(value, why)`` over lattice ``inner``: the reasons join by union, none at top."""

    def __init__(self, inner):
        self.inner = inner
        self.bottom, self.top = (inner.bottom, frozenset()), (inner.top, frozenset())

    def of(self, v, why):
        """``(v, why)``, no reasons where ``v`` is top."""
        return v, (frozenset() if v == self.inner.top else frozenset(why))

    def join(self, a, b):
        """Values and reasons joined."""
        return self.of(self.inner.join(a[0], b[0]), a[1] | b[1])

    def meet(self, a, b):
        """Values met, reasons of both."""
        return self.of(self.inner.meet(a[0], b[0]), a[1] & b[1])

    def leq(self, a, b):
        """By value, then reasons."""
        return self.inner.leq(a[0], b[0]) and (a[0] != b[0] or a[1] <= b[1])


class Map(_Base):
    """``{key: element}`` of ``inner``, a missing key ``default`` (``inner``'s top or bottom)."""

    def __init__(self, inner, default="top"):
        self.inner, self.open = inner, default == "top"
        self.bottom = {}
        self.top = {} if self.open else None

    @staticmethod
    def pointwise(a, b, op, both):
        """``op`` of each key's elements, over the keys of ``both`` maps or of either (a key
        of one alone keeping its element)."""
        if both:
            return {k: op(a[k], b[k]) for k in a.keys() & b.keys()}
        out = dict(a)
        for k, v in b.items():
            out[k] = op(out[k], v) if k in out else v
        return out

    def join(self, a, b):
        """Pointwise; a key missing on either side is top where missing means top."""
        out = self.pointwise(a, b, self.inner.join, self.open)
        return {k: v for k, v in out.items() if v != self.inner.top} if self.open else out

    def meet(self, a, b):
        """Pointwise; a key missing on one side takes the other's where missing means top."""
        return self.pointwise(a, b, self.inner.meet, not self.open)

    def leq(self, a, b):
        """Pointwise."""
        if self.open:
            return all(k in a and self.inner.leq(a[k], v) for k, v in b.items())
        return all(k in b and self.inner.leq(v, b[k]) for k, v in a.items())


class Stack(_Base):
    """A bounded stack of ``inner`` elements, None unknown: equal depths join item by item."""

    top = None

    def __init__(self, inner, depth):
        self.inner, self.depth = inner, depth
        self.bottom = NOTHING

    def join(self, a, b):
        """Items joined at an equal depth, else unknown."""
        got = _either(a, b, NOTHING)
        return _items(a, b, self.inner.join, None) if got is _NEITHER else got

    def meet(self, a, b):
        """Items met at an equal depth, unknown meeting to the other, else nothing."""
        got = _either(a, b, None)
        return _items(a, b, self.inner.meet, NOTHING) if got is _NEITHER else got

    def leq(self, a, b):
        """Whether ``a`` is nothing, ``b`` unknown, or ``b`` holds ``a`` item by item."""
        if a is NOTHING or b is None:
            return True
        return (
            a is not None
            and b is not NOTHING
            and len(a) == len(b)
            and all(map(self.inner.leq, a, b))
        )

    def push(self, s, item):
        """``s`` with ``item`` on top, unknown past the depth."""
        return None if s is None or len(s) >= self.depth else (*s, item)

    @staticmethod
    def pop(s, n=1):
        """``s`` without its top ``n`` items, unknown where it holds fewer."""
        return None if s is None or len(s) < n else s[: len(s) - n]


class Product(_Base):
    """Tuples of elements of ``lattices``, joined component by component."""

    def __init__(self, *lattices):
        self.parts = lattices
        self.bottom = tuple(p.bottom for p in lattices)
        self.top = tuple(p.top for p in lattices)

    def each(self, name, a, b):
        """Each component's lattice operation ``name`` of ``a``'s and ``b``'s."""
        return [getattr(p, name)(x, y) for p, x, y in zip(self.parts, a, b)]

    def join(self, a, b):
        """Componentwise join."""
        return tuple(self.each("join", a, b))

    def meet(self, a, b):
        """Componentwise meet."""
        return tuple(self.each("meet", a, b))

    def leq(self, a, b):
        """Componentwise order."""
        return all(self.each("leq", a, b))


def _items(a, b, op, other):
    """``op`` of two stacks' items at an equal depth, else ``other``."""
    if a is None or b is None or a is NOTHING or b is NOTHING or len(a) != len(b):
        return other
    return tuple(op(x, y) for x, y in zip(a, b))

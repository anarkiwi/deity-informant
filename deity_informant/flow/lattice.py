"""Lattices the dataflow solver joins (docs/flow.md, *Lattices*).

A lattice is an object with ``bottom``, ``top``, ``join``, ``meet``, ``leq`` and ``widen``
over plain values: Python ints as bitsets, frozensets, tuples and dicts.
"""

from __future__ import annotations

import functools
import math
import operator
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
    "Links",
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
        if not b & (b - 1):
            return [b.bit_length() - 1] if b else []
        return list(_members(b))


@functools.lru_cache(maxsize=1 << 14)
def _members(b):
    """The positions of the set bits of ``b``, ascending, as a tuple."""
    out = []
    while b:
        low = b & -b
        out.append(low.bit_length() - 1)
        b ^= low
    return tuple(out)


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


@functools.lru_cache(maxsize=1 << 12)
def _identity(values):
    """Entries of each byte of ``values`` to itself, shared: links never change entries in
    place."""
    return {v: 1 << v for v in ByteSet.members(values)}


class Links(_Base):
    """Values related through shared roots: ``(roots, links)``, ``roots`` ``{root: bytes}`` the
    values each root may hold and ``links`` ``{slot: (root, entries)}``, ``entries`` ``{root
    value: bytes}`` the bytes the slot may hold where the root holds that value. Slots linked
    to one root hold, together, their entries of one of its values: narrowing one slot narrows
    the root and with it every other. A slot of no link holds its values independently."""

    bottom = None
    top = ({}, {})

    @staticmethod
    def _linked(a, slot):
        """``(root, entries, its values)`` of ``slot``'s link, None where it has none."""
        got = a[1].get(slot)
        return None if got is None else (*got, a[0][got[0]])

    @classmethod
    def values(cls, a, slot):
        """The bytes ``slot`` may hold by its link, None where it has none."""
        got = cls._linked(a, slot)
        if got is None:
            return None
        return functools.reduce(operator.or_, (e for r, e in got[1].items() if got[2] >> r & 1), 0)

    @staticmethod
    def _gc(roots, links):
        """``(roots, links)`` keeping the roots some slot links."""
        used = {rid for rid, _ in links.values()}
        return {r: v for r, v in roots.items() if r in used}, links

    @classmethod
    def link(cls, a, slot, got):
        """``a`` with ``slot`` linked as ``got`` (``(root, entries)``), or unlinked for None."""
        links = dict(a[1])
        if got is None:
            if slot not in links:
                return a
            del links[slot]
        else:
            links[slot] = got
        return cls._gc(a[0], links)

    @classmethod
    def drop(cls, a, keep):
        """``a`` with only the slots ``keep(slot)`` holds linked."""
        links = {k: v for k, v in a[1].items() if keep(k)}
        return a if len(links) == len(a[1]) else cls._gc(a[0], links)

    @classmethod
    def root(cls, a, slot, rid, values):
        """``a`` with ``slot`` the root ``rid`` holding ``values``, each value its own byte;
        slots linked to an earlier ``rid`` unlinked."""
        links = {k: v for k, v in a[1].items() if v[0] != rid}
        links[slot] = (rid, _identity(values))
        roots = dict(a[0])
        roots[rid] = values
        return cls._gc(roots, links)

    @staticmethod
    def mapped(entries, fn):
        """Entries of the bytes ``fn(byte)`` (a set) each entry's bytes map to."""
        return {
            r: functools.reduce(operator.or_, map(fn, ByteSet.members(e)), 0)
            for r, e in entries.items()
        }

    @classmethod
    def narrow(cls, a, slot, v):
        """``(a', changed)``: ``a`` with ``slot`` kept to bytes ``v`` and every slot linked to
        its root to the root values left, ``changed`` ``{slot: bytes}`` of the slots whose
        bytes shrank; None where no root value is left."""
        got = cls._linked(a, slot)
        if got is None:
            return a, {}
        rid, entries, live = got
        keep = 0
        for r, e in entries.items():
            if e & v:
                keep |= 1 << r
        keep &= live
        if not keep:
            return None
        if keep == live:
            return a, {}
        roots = dict(a[0])
        roots[rid] = keep
        links, changed = dict(a[1]), {}
        for k, (r, es) in a[1].items():
            if r != rid:
                continue
            new, before, after = {}, 0, 0
            for x, e in es.items():
                if live >> x & 1:
                    before |= e
                    if keep >> x & 1:
                        new[x] = e
                        after |= e
            links[k] = (rid, new)
            if after != before:
                changed[k] = after
        return (roots, links), changed

    @classmethod
    def join(cls, a, b):
        """The links both hold to one root, root value by root value, its values those of
        either."""
        if a == b or b is None:
            return a
        if a is None:
            return b
        links = {}
        for k, (rid, ea) in a[1].items():
            got = b[1].get(k)
            if got is None or got[0] != rid:
                continue
            if got[1] is ea or got[1] == ea:
                links[k] = got
                continue
            e = dict(ea)
            for x, bs in got[1].items():
                e[x] = e.get(x, 0) | bs
            links[k] = (rid, e)
        roots = {rid: a[0][rid] | b[0][rid] for rid, _ in links.values()}
        return roots, links

    @classmethod
    def meet(cls, a, b):
        """The links of either, those of both to one root value by value; nothing where a slot
        links to two roots."""
        if a is None or b is None:
            return None
        links, roots = dict(a[1]), dict(a[0])
        for rid, v in b[0].items():
            roots[rid] = roots.get(rid, v) & v
        for k, (rid, eb) in b[1].items():
            got = links.get(k)
            if got is None:
                links[k] = (rid, eb)
            elif got[0] != rid:
                return None
            else:
                ea = got[1]
                links[k] = (rid, {x: ea[x] & e for x, e in eb.items() if x in ea})
        return cls._gc(roots, links)

    @staticmethod
    def leq(a, b):
        """Whether every link of ``b`` is one of ``a``'s, within it root value by value."""
        if a is None or b is None:
            return a is None
        for k, (rid, eb) in b[1].items():
            got = a[1].get(k)
            live = a[0].get(rid, 0)
            if got is None or got[0] != rid or not Bits.leq(live, b[0][rid]):
                return False
            if any(live >> x & 1 and not Bits.leq(e, eb.get(x, 0)) for x, e in got[1].items()):
                return False
        return True


def _items(a, b, op, other):
    """``op`` of two stacks' items at an equal depth, else ``other``."""
    if a is None or b is None or a is NOTHING or b is NOTHING or len(a) != len(b):
        return other
    return tuple(op(x, y) for x, y in zip(a, b))

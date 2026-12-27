"""Read a truth value as the carry of a sum of bytes: bit 8 of an integer from 0 to 511.

A carry of the processor is a comparison: of a byte sum with what it adds (``a + b < a``), of
integers that do not wrap (``b <= a``), or of a byte with zero (a step). A chain's carry joins
those of its two additions, the second adding to the low byte of the first.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import product

SUMS = ("arith.addi", "arith.subi")
EQ, NE, SLT, SGE = 0, 1, 2, 5
#: The unsigned predicates as ``a < b``: whether of the operands swapped, whether its inverse.
LESS = {6: (False, False), 7: (True, True), 8: (True, False), 9: (False, True)}


@dataclass(frozen=True)
class Sum:
    """An integer sum: ``(value, sign)`` terms, a truth value's among them and a value added
    twice in two, and a constant."""

    terms: tuple
    k: int

    def negated(self):
        """The sum whose bit 8 is the inverse of this one's."""
        return Sum(tuple((v, -n) for v, n in self.terms), 511 - self.k)


@dataclass(frozen=True)
class Before:
    """The byte one less than ``byte``, which no operation need compute."""

    byte: str


def is_truth(f, v):
    """Whether ``v`` is a truth value by how it is computed: a flag, the low bit of a
    byte, or the inverse of either."""
    if f.is_flag(v, set()):
        return True
    d = f.defining(v, "arith.andi", "arith.subi", "arith.xori", "arith.shrui")
    if d is None or f.types[v] != "i8":
        return False
    if d.name == "arith.shrui":
        return f.const_of(d.args[1]) == 7
    if 1 not in map(f.const_of, d.args):
        return False
    return d.name == "arith.andi" or any(is_truth(f, a) for a in d.args)


def carries(f, forms, bits):
    """Each :class:`Sum` whose bit 8 is the sum of ``bits``, ``(truth value, inverted)``, one
    or two; ``forms`` gives the sum each byte is (``total`` and ``of``)."""
    ways = [[s.negated() if flip else s for s in _readings(f, forms, v)] for v, flip in bits]
    found = ways[0] if len(ways) == 1 else _joined(forms, ways)
    seen = {}
    for s in found:
        if len(s.terms) <= 3 and not any(isinstance(v, Before) for v, _ in s.terms):
            seen.setdefault((frozenset(Counter(s.terms).items()), s.k), s)
    return list(seen.values())


def _readings(f, forms, v):
    """Each :class:`Sum` whose bit 8 is truth value ``v``."""
    d = f.defs.get(v)
    kind = d.name.removeprefix("arith.") if d is not None else None
    if kind == "cmpi":
        return _compared(f, d)
    if kind in ("extui", "trunci"):
        return _readings(f, forms, d.args[0]) if is_truth(f, d.args[0]) else []
    if kind not in ("xori", "subi", "ori", "andi") or not is_truth(f, v):
        return []
    k = [f.const_of(a) for a in d.args]
    if kind == "subi" or kind == "xori" and k[1] is not None:
        inner = d.args[1] if kind == "subi" else d.args[0]
        inverts = k[0] == 1 if kind == "subi" else k[1] & 1
        return [s.negated() for s in _readings(f, forms, inner)] if inverts else []
    ways = [_readings(f, forms, a) for a in d.args]
    if kind != "andi":
        return _joined(forms, ways)
    return [s.negated() for s in _joined(forms, [[s.negated() for s in w] for w in ways])]


def _joined(forms, ways):
    """Each sum of two whose carries exclude each other, one of each of ``ways``: one adds to
    the low byte of the other."""
    out = []
    for pair in product(*ways) if len(ways) == 2 else ():
        for first, then in (pair, pair[::-1]):
            for i, (v, n) in enumerate(then.terms):
                low = forms.total([(v.byte, 1)], -1) if isinstance(v, Before) else forms.of(v)
                if n == 1 and low == forms.total(first.terms, first.k):
                    rest = then.terms[:i] + then.terms[i + 1 :]
                    out.append(_gathered((*first.terms, *rest), first.k + then.k))
    return out


def _compared(f, d):
    """:func:`_readings` of comparison ``d``."""
    (a, b), test = d.args, d.int_prop("predicate")
    if test in LESS:
        swap, inverted = LESS[test]
        found = _less(f, *((b, a) if swap else (a, b)))
        return [s.negated() for s in found] if inverted else found
    k = f.const_of(b)
    if k is None or f.types[a] != "i8":
        return []
    top = f.defining(a, "arith.andi") if test in (EQ, NE) and k == 0 else None
    if top and 128 in [(f.const_of(x) or 0) & 255 for x in top.args]:
        a, test = next(x for x in top.args if f.const_of(x) is None), SLT if test == NE else SGE
    if test in (SLT, SGE):
        found = [Sum(((a, 1),), 128)] if k == 0 else []
    elif test in (EQ, NE):
        found = [Sum(((Before(a), 1),), 1)] if k == 0 else []
        for terms, c in [*_wrapped(f, a), (((a, 1),), 0)]:
            at = (k - c) & 255
            if len(terms) == 1 and at in (0, 255):
                (v, _), up = terms[0], at == 255
                found.append(Sum(((v, 1 if up else -1),), 1 if up else 256))
    else:
        return []
    return found if test in (EQ, SLT) else [s.negated() for s in found]


def _less(f, a, b):
    """:func:`_readings` of ``a < b``: the carry of ``a`` as a sum adding ``b``, else the
    borrow of ``b - a - 1``."""
    k = f.const_of(b)
    for terms, c in _wrapped(f, a):
        if (b, 1) in terms or k is not None and c == k & 255:
            return [Sum(terms, c)]
    low, high = _whole(f, a), _whole(f, b)
    if low is None or high is None:
        return []
    return [_gathered((*high[0], *((v, -n) for v, n in low[0])), high[1] - low[1] + 255)]


def _wrapped(f, v):
    """``(terms, k)`` of byte ``v`` as a sum, modulo 256, of two bytes or one and a constant."""
    d = f.defining(v, *SUMS) if f.types[v] == "i8" else None
    if d is None:
        return []
    (a, b), add = d.args, d.name == SUMS[0]
    j, k = f.const_of(a), f.const_of(b)
    if k is not None:
        return [(((a, 1),), (k if add else -k) & 255)]
    if not add:
        return []
    return [(((a, 1), (b, 1)), 0) if j is None else (((b, 1),), j & 255)]


def _whole(f, v):
    """``(terms, k)`` of ``v`` as an integer sum of bytes that does not wrap, or None."""
    if (k := f.const_of(v)) is not None:
        return (), k & (1 << f.width(v)) - 1
    if f.types[v] in ("i1", "i8"):
        return ((v, 1),), 0
    d = f.defining(v, "arith.extui", SUMS[0])
    parts = [_whole(f, a) for a in d.args] if d else [None]
    if None in parts:
        return None
    return tuple(t for terms, _ in parts for t in terms), sum(k for _, k in parts)


def _gathered(terms, k):
    """The :class:`Sum` of ``terms`` and ``k``, less those that cancel."""
    total = Counter()
    for v, n in terms:
        total[v] += n
    return Sum(tuple((v, 1 if n > 0 else -1) for v, n in total.items() for _ in range(abs(n))), k)

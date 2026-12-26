"""Recover word arithmetic from the carries byte operations hand each other.

A carry is bit 8 of an integer sum ``S`` of bytes. Which sum is decided by its values over
every value of the bytes it tests (:func:`_threshold`), not by how the test is spelled, and
a byte ``H + (S >> 8)`` is the high byte of the word ``256 * H + S`` for any sum ``H``.
"""

from collections import Counter
from dataclasses import dataclass, replace
from functools import partial
from itertools import permutations, product

import numpy as np

#: Every value of two bytes and of a truth value, broadcast against each other.
U, V, C = np.ogrid[:256, :256, :2]
#: The operations computing a truth value, and those joining one to a byte.
LOGIC = {
    "arith.ori",
    "arith.andi",
    "arith.xori",
    "arith.subi",
    "arith.extui",
    "arith.trunci",
    "arith.cmpi",
}
MASKS = {"arith.andi", "arith.ori", "arith.xori"}
JOIN = {"arith.addi", "arith.subi", "arith.ori", "arith.shli", "arith.extsi"}
SUMS = ("arith.addi", "arith.subi")
SHIFTS = ("arith.shli", "arith.shrui")
BITS = ("arith.ori", "arith.shli", "arith.shrui", "arith.andi")
CASTS = ("arith.trunci", "arith.extui")
NARROW = ("i1", "i8", "i16")
IO = ("@io_read", "@io_write")
#: What but arithmetic a block stepping a byte may hold, one store at most.
STEPS = {"memref.load", "memref.store"}


@dataclass(frozen=True)
class Sum:
    """An integer sum: ``(value, sign)`` terms, a truth value's among them, and a constant."""

    terms: tuple
    k: int

    def negated(self):
        """The sum whose bit 8 is the inverse of this one's."""
        return Sum(tuple((v, -n) for v, n in self.terms), 511 - self.k)


def _truth(f, v):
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
    return d.name == "arith.andi" or any(_truth(f, a) for a in d.args)


def _complement(f, d):
    """Whether operation ``d`` inverts every bit of a byte."""
    return d.name == "arith.xori" and any((f.const_of(a) or 0) & 255 == 255 for a in d.args)


def _reads(f, g, cut=None, through=False):
    """Each way of reading truth value ``g`` as a test of at most two bytes and a truth
    value (``cut``, or each test under ``g`` in turn), ``(bytes, truth)``: the bytes it
    compares, then the operands of their sums, then (``through``) of masks."""
    found, truths, sums, tests, masks = [], [], [], [], []

    def leaf(v):
        into = truths if v == cut or _truth(f, v) else found
        if f.const_of(v) is None and v not in into and v not in sums:
            into.append(v)

    def visit(v, below):
        d, flag = f.defs.get(v), _truth(f, v)
        if f.const_of(v) is not None or v == cut or below and flag:
            leaf(v)
            return True
        if below and f.types[v] == "i8":
            if d is not None and d.name in MASKS and any(f.const_of(a) is not None for a in d.args):
                masks.append(v)
                if through:
                    return all(visit(a, True) for a in d.args)
            leaf(v)
            return True
        if d is None or not d.name.startswith("arith.") or (not below and d.name not in LOGIC):
            return False
        if d.name == "arith.cmpi" and v != g:
            tests.append(v)
        return all(visit(a, below or not _truth(f, a)) for a in d.args)

    if not visit(g, False):
        return
    while True:
        if 0 < len(found) <= 2 and len(truths) <= 1:
            yield tuple(found), truths[0] if truths else None
        was, found = found, []
        terms = {v: d.args for v in was if (d := f.defs.get(v)) and _sums(f, d)}
        fed = [v for v, args in terms.items() if any(a in was or _truth(f, a) for a in args)]
        sums += fed or [
            v for v, args in terms.items() if any(f.const_of(a) is not None for a in args)
        ]
        for v in was:
            for a in f.defs[v].args if v in sums else (v,):
                leaf(a)
        if found == was:
            break
    for v in tests if cut is None else ():
        yield from _reads(f, g, v, through)
    if masks and cut is None and not through:
        yield from _reads(f, g, None, True)


def _sums(f, d):
    """Whether operation ``d`` is a sum of its operands."""
    return d.name in SUMS or _complement(f, d)


def _table(f, v, found, truth):
    """The values of ``v`` over every value of the bytes ``found`` and of ``truth``."""
    env = dict(zip(found, (U, V)))
    if truth is not None:
        env[truth] = C
    got = f.values(v, env)
    shape = (256, 256 if len(found) > 1 else 1, 2 if truth is not None else 1)
    return None if got is None else np.broadcast_to(got, shape)


def _threshold(table, found, truth):
    """The :class:`Sum` of the bytes ``found`` and ``truth`` whose bit 8 is ``table``
    (:func:`_table`), or None: each term has the sign ``table`` grows with, and the constant
    puts the least sum it holds for at 256."""
    terms, total = [], 0
    for axis, (v, grid) in enumerate(zip((*found, *(None,) * (2 - len(found)), truth), (U, V, C))):
        if v is not None:
            up = int(table.take(-1, axis).sum()) - int(table.take(0, axis).sum())
            if not up:
                return None
            terms.append((v, 1 if up > 0 else -1))
            total = total + terms[-1][1] * grid
    total = np.broadcast_to(total, table.shape)
    least = int(total[table != 0].min())
    if total[table == 0].max() >= least or total.min() + 256 < least or total.max() >= least + 256:
        return None
    return Sum(tuple(terms), 256 - least)


def _carries(f, bits):
    """Each :class:`Sum` whose bit 8 is the sum of ``bits``, ``(truth value, inverted)``."""
    for found, truth in _reads(f, bits[0][0]):
        tables = [_table(f, g, found, truth) for g, _ in bits]
        if all(t is not None for t in tables):
            total = sum((t ^ flip for t, (_, flip) in zip(tables, bits)), 0)
            if total.max() == 1 and (got := _threshold(total, found, truth)):
                yield got


def _under(terms, k, truths):
    """``(high, bits)`` of the byte sum ``terms + k`` and the ``(truth value, sign)`` s
    ``truths``: the :class:`Sum` left once each is one of ``bits`` (:func:`_carries`) added."""
    return Sum(tuple(terms), k - sum(n < 0 for _, n in truths)), tuple(
        (g, n < 0) for g, n in truths
    )


class _Forms:
    """The sum of values each byte is, modulo 256."""

    def __init__(self, f):
        self.f, self.memo, self.index = f, {}, {}
        for op in f.walk():
            if op.res and f.types[op.res[0]] == "i8" and _sums(f, op):
                self.index.setdefault(self.of(op.res[0]), []).append(op.res[0])

    def total(self, terms, k=0):
        """The sum of ``terms`` (:class:`Sum`'s) and ``k`` as ``(terms, constant)``."""
        total = Counter()
        for v, n in terms:
            inner, c = self.of(v)
            k += n * c
            for w, m in inner:
                total[w] += n * m
        return frozenset((v, n & 255) for v, n in total.items() if n & 255), k & 255

    def of(self, v):
        """:meth:`total` of value ``v``."""
        if v not in self.memo:
            self.memo[v] = self.read(v)
        return self.memo[v]

    def read(self, v):
        """:meth:`of` ``v`` by the operation computing it."""
        f, d = self.f, self.f.defs.get(v)
        if (k := f.const_of(v)) is not None:
            return frozenset(), k & 255
        if d is not None and f.types[v] == "i1" and d.name == "arith.xori":
            for a, b in (d.args, d.args[::-1]):
                if f.const_of(b) is not None:
                    return self.total([(a, -1)], 1) if f.const_of(b) & 1 else self.of(a)
        elif d is not None and f.types[v] != "i1":
            if d.name in SUMS:
                return self.total(zip(d.args, (1, 1 if d.name == "arith.addi" else -1)))
            if _complement(f, d) and f.types[v] == "i8":
                return self.total([(a, -1) for a in d.args if f.const_of(a) is None], -1)
            if d.name == "arith.extui" or d.name == "arith.trunci" and f.types[v] != "i1":
                return self.of(d.args[0])
            if d.name == "arith.extsi" and f.types[d.args[0]] == "i1":
                return self.total([(d.args[0], -1)])
        return frozenset({(v, 1)}), 0

    def ordered(self, low, lows):
        """:class:`Sum` ``low`` with its terms in the order the first of ``lows`` adds them."""
        f, want, at = self.f, {v for v, _ in low.terms}, []
        todo = list(lows[:1])
        while todo:
            v = todo.pop()
            d = f.defs.get(v)
            if v in want:
                at.append(v)
            elif d is not None and (_sums(f, d) or d.name in CASTS):
                todo += d.args[::-1]
        rank = {v: i for i, v in enumerate(at)}
        return replace(low, terms=tuple(sorted(low.terms, key=lambda t: rank.get(t[0], len(at)))))

    def around(self, high, low):
        """Whether the bytes ``high`` adds are those ``low`` does: a byte taking its own carry."""
        return self.total(high.terms)[0] == self.total(low.terms)[0]

    def lows(self, low):
        """The values computed as the low byte of :class:`Sum` ``low`` after its terms."""
        f, own = self.f, {v for v, _ in low.terms}
        ops = [f.defs[v] for v in own if v in f.defs]
        return [
            v
            for v in self.index.get(self.total(low.terms, low.k), ())
            if v not in own and all(f.after(o, f.defs[v]) for o in ops)
        ]


def _joined(f, r, linked):
    """``(terms, constant)`` of the sum the byte ``r`` is, read down to the truth values in it."""
    terms, k = [], 0

    def has(v, depth=0):
        if v in linked or f.const_of(v) is not None:
            return False
        if _truth(f, v):
            return True
        d = f.defs.get(v)
        if d is None or not (_sums(f, d) or d.name == "arith.extsi"):
            return False
        return depth < 4 and any(has(a, depth + 1) for a in d.args)

    def visit(v, n):
        nonlocal k
        d = f.defs.get(v)
        if f.const_of(v) is not None:
            k += n * f.const_of(v)
        elif _truth(f, v) or not has(v):
            terms.append((v, n))
        elif d.name == "arith.extsi":
            visit(d.args[0], -n)
        elif d.name in SUMS:
            visit(d.args[0], n)
            visit(d.args[1], n if d.name == "arith.addi" else -n)
        else:
            k -= n
            visit(next(a for a in d.args if f.const_of(a) is None), -n)

    if f.types.get(r) == "i8" and not _truth(f, r) and has(r):
        visit(r, 1)
    return terms, k


def _depends(f, value, source):
    """Whether computing ``value`` consumes ``source``."""
    seen, todo = set(), [value]
    while todo:
        v = todo.pop()
        if v == source:
            return True
        op = f.defs.get(v)
        if op and v not in seen and f.after(f.defs[source], op):
            seen.add(v)
            todo.extend(op.args)
    return False


def _adjacent(f, low, high):
    """Direct byte reads at successive addresses with the same SSA offset."""
    a, b = (f.defining(v, "memref.load") for v in (low, high))
    if not a or not b or a.args[0] != b.args[0] or a.args[0] not in f.globals:
        return False
    start, i = f.split(f.address(a))
    end, j = f.split(f.address(b))
    return j == i and end == start + 1


def _paired(f, high, low):
    """Whether bytes ``high`` and ``low`` are read at one index from different bases."""
    x, y = (f.defining(v, "memref.load") if isinstance(v, str) else None for v in (high, low))
    if not x or not y:
        return False
    (c, i), (d, j) = f.split(f.address(x)), f.split(f.address(y))
    return i == j and c != d


def _looped(f, high, low):
    """Whether bytes ``high`` and ``low`` are values of one loop's head, each of which some
    way back to it passes on changed."""
    head = f.arg_block.get(high)
    if head is None or f.arg_block.get(low) is not head or high == low:
        return False
    back = [{id(o) for o, i, _ in f.arg_src.get(v, ()) if o.args[i] != v} for v in (high, low)]
    return any(
        id(o) in back[0] & back[1] and f.dominates(head.name, o.parent.name)
        for o, *_ in f.arg_src.get(high, ())
    )


def _updated(f, v):
    """Whether byte ``v`` is read from where the function stores one."""
    d = f.defining(v, "memref.load")
    return d is not None and any(
        o.name == "memref.store" and o.args[1:] == d.args for o in f.users.get(d.args[-1], ())
    )


def _signed16(k):
    """``k`` modulo 65536, nearest zero."""
    return (k + 0x8000 & 0xFFFF) - 0x8000


def _pairs(f, high, low, computed, halved=lambda h, l: False):
    """The bytes of the word :class:`Sum` ``256 * high + low`` as ``(high, low, sign)`` words
    (either byte None) and its constant, or None where nothing shows they belong together:
    each high byte needs a low one of its sign, one read beside it where only one is there
    and the low byte is not ``computed``. Of several ways the one whose bytes lie closest,
    then the one in the order of the terms, as a program adds both halves."""

    def score(h, l):
        if h[1] != l[1] or _truth(f, l[0]):
            return None
        if _adjacent(f, l[0], h[0]) or halved(h[0], l[0]):
            return 3
        if _paired(f, h[0], l[0]) or _looped(f, h[0], l[0]):
            return 1 + (_updated(f, h[0]) == _updated(f, l[0]))
        return 0 if computed or len(high.terms) > 1 else None

    best, n = None, len(high.terms)
    for pick in permutations(range(len(low.terms)), n):
        scores = [score(h, low.terms[i]) for h, i in zip(high.terms, pick)]
        if None not in scores:
            rank = sum(scores), sum(i == j for j, i in enumerate(pick))
            best = max(best or (rank, pick), (rank, pick), key=lambda x: x[0])
    k = high.k * 256 + low.k
    if best is None or len([v for v, _ in low.terms if not _truth(f, v)]) > 1 < abs(_signed16(k)):
        return None
    above = dict(zip(best[1], (h for h, _ in high.terms)))
    words = [(above.get(i), l, n) for i, (l, n) in enumerate(low.terms)]
    return sorted(words, key=lambda w: (w[2] < 0, w[0] is None and _truth(f, w[1]))), k


def _volatile(f, access):
    """Whether ``access`` may reach a volatile byte."""
    lo, hi = f.addr_iv(access)
    return bool(f.mod.mem.vol[lo : hi + 1].any())


def _same(f, v, want):
    """The bytes computed from byte ``v`` alone that hold ``want`` (its values over ``U``
    or ``V``, whichever ``v`` is given as) for every value of it."""
    near = [u.res[0] for u in f.users.get(v, ()) if u.res]
    near += [u.res[0] for x in near for u in f.users.get(x, ()) if u.res]
    grid = U if want.shape[0] == 256 else V
    return [
        x
        for x in dict.fromkeys(near)
        if f.types.get(x) == "i8"
        and (got := f.values(x, {v: grid})) is not None
        and np.array_equal(np.broadcast_to(got, want.shape), want)
    ]


def _bits(f, v, found, under):
    """Add to ``found`` the bytes ``v`` joins bits of, by shifts and masks with constants,
    and to ``under`` the operations joining them."""
    d = f.defining(v, *BITS, *CASTS)
    through = d is not None and (
        f.types[d.args[0]] in NARROW
        if d.name in CASTS
        else d.name == "arith.ori" or any(f.const_of(a) is not None for a in d.args)
    )
    if not through or f.types[v] not in NARROW:
        if v not in found:
            found.append(v)
        return
    under.append(id(d))
    for a in d.args:
        if f.const_of(a) is None:
            _bits(f, a, found, under)


def _place(f, access):
    """The address of ``access`` as a constant and the value added to it, a byte as itself
    however often it is widened."""
    c, i = f.split(f.address(access))
    d = f.defining(i, "arith.extui") if i is not None else None
    return c, d.args[0] if d else i


def _disjoint(f, store, load):
    """Whether ``store`` leaves the byte ``load`` reads alone."""
    (c, i), (d, j) = _place(f, store), _place(f, load)
    if i == j:
        return c != d
    (lo, hi), (x, y) = f.addr_iv(store), f.addr_iv(load)
    return hi < x or y < lo


def _between(f, a, b):
    """The blocks a path from block ``a`` to the block ``b`` it dominates runs through."""
    preds = {}
    for blk in f.blocks:
        for name in blk.ops[-1].succs:
            preds.setdefault(name, []).append(blk)
    seen, todo = {}, list(preds.get(b.name, ())) if a is not b else []
    while todo:
        blk = todo.pop()
        if blk is not a and blk.name not in seen:
            seen[blk.name] = blk
            todo += preds.get(blk.name, ())
    return list(seen.values())


def _hoist(f, site, end, values):
    """Move what ``values`` are computed from between ``site`` and the later ``end`` up to
    ``site``, across writes that leave the bytes they read alone; False where they cannot
    move."""
    (block, i), (last, j) = f.where[id(site)], f.where[id(end)]
    middle = _between(f, block, last)
    if last in middle:
        return False
    paths = (
        [block.ops[i:j]]
        if block is last
        else [last.ops[:j], *(b.ops for b in middle), block.ops[i:]]
    )
    need, moving, loads = {v for v in values if isinstance(v, str)}, [], []
    todo = list(need)
    region = {id(o): o for ops in paths for o in ops}
    while todo:
        v = todo.pop()
        op = f.defs.get(v)
        if op is None or id(op) not in region:
            at = f.arg_block.get(v)
            if op is None and at is not None and not f.dominates(at.name, block.name):
                return False
            continue
        if op is site or not op.name.startswith(("arith.", "memref.load")):
            return False
        if op.name == "memref.load":
            if _volatile(f, op):
                return False
            loads.append(op)
        if op not in moving:
            moving.append(op)
        todo += op.args
    for op in region.values() if loads else ():
        if op.name == "memref.store":
            if not all(f.after(load, op) or _disjoint(f, op, load) for load in loads):
                return False
        elif not op.name.startswith(("arith.", "memref.", "cf.")):
            if op.prop("callee") != "@io_write":
                return False
    moved = {id(op) for op in moving}
    order = [o for b in f.blocks for o in b.ops if id(o) in moved]
    order.sort(key=lambda o: _depth(f, o, moved))
    for b in {id(b): b for b in (block, last, *middle)}.values():
        kept = [o for o in b.ops if id(o) not in moved]
        if b is block:
            at = next(k for k, o in enumerate(kept) if o is site)
            kept[at:at] = order
            for o in order:
                o.parent = block
        b.ops = kept
        for k, o in enumerate(kept):
            f.where[id(o)] = b, k
    return True


def _depth(f, op, among):
    """How many operations of ``among`` (ids) computing ``op`` depends on, one after another."""
    inner = [f.defs[a] for a in op.args if a in f.defs and id(f.defs[a]) in among]
    return 1 + max((_depth(f, o, among) for o in inner), default=0)


def _steps(f):
    """Blocks a branch enters to step one byte, in memory or passed on, and rejoin its
    other side: ``(branch, block, join, taken, passed)``, ``passed`` what that side passes."""
    for blk in f.blocks:
        term = blk.ops[-1]
        edges = term.edges() if term.name == "cf.cond_br" else []
        for (name, idx, taken), (join, other, _) in (edges, edges[::-1]) if edges else ():
            step = f.block_of[name]
            ops, out = step.ops, step.ops[-1]
            if f.pred_counts()[name] != 1 or out.name != "cf.br" or out.succs != [join]:
                continue
            kinds = [o.name for o in ops[:-1] if not o.name.startswith("arith.")]
            if kinds.count("memref.store") > 1 or set(kinds) - STEPS or idx or step.args:
                continue
            inside = {id(o) for o in ops}
            local = all(id(u) in inside for o in ops for r in o.res for u in f.users.get(r, ()))
            if local:
                yield term, step, join, taken, [term.args[k] for k in other]


def _found(f, store, block, i):
    """The byte the last access of what ``store`` writes among the first ``i`` operations of
    ``block`` read or stored; None where one of them may write it, "" where none reaches it."""
    for o in block.ops[:i][::-1]:
        if o.name.startswith("memref.") and o.args[-2:] == store.args[1:]:
            return (o.res or o.args)[0]
        calm = o.name.startswith(("arith.", "memref.load", "memref.get_global", "cf."))
        calm |= o.name == "memref.store" and _disjoint(f, o, store)
        if not calm and not (o.name == "func.call" and o.prop("callee") in IO):
            return None
    return ""


def _enters(f, block):
    """The terminators with an edge to ``block``, one per edge."""
    return [b.ops[-1] for b in f.blocks for s in b.ops[-1].succs if s == block.name]


def _held(f, store, block, i):
    """The byte what ``store`` writes holds before operation ``i`` of ``block``, where the one
    way there read or stored it; else None."""
    while (v := _found(f, store, block, i)) == "":
        ways = _enters(f, block)
        if len(ways) != 1:
            return None
        block = ways[0].parent
        i = len(block.ops)
    return v


def _holds(f, store, v, block, i):
    """Whether the byte ``store`` writes holds ``v`` before operation ``i`` of ``block``: every
    path there last read it from the byte or stored it, around a loop by induction."""
    seen, todo = set(), [(block, i, v)]
    while todo:
        block, i, v = todo.pop()
        if got := _found(f, store, block, i):
            if got != v:
                return False
            continue
        ends, own = _enters(f, block), f.arg_block.get(v) is block
        if got is None or not ends or v in f.defs and f.defs[v].parent is block:
            return False
        ways = [(o, o.args[k]) for o, k, _ in f.arg_src[v]] if own else [(o, v) for o in ends]
        for o, passed in ways:
            if (id(o), passed) not in seen:
                seen.add((id(o), passed))
                todo.append((o.parent, len(o.parent.ops), passed))
    return True


def _stepped(f, term, step):
    """``(operation, byte)`` of the one sum in ``step`` (:func:`_steps`) of a byte and a
    constant: a value from before the branch ``term`` it passes on, or the byte its store
    writes back, where the stored-to byte still holds it; None otherwise."""
    store = next((o for o in step.ops if o.name == "memref.store"), None)
    sums = [o for o in step.ops if o.name in SUMS and f.types[o.res[0]] == "i8"]
    ups = [(o, a) for o in sums for a in o.args if f.const_of(a) is None]
    loads = [o for o in step.ops if o.name == "memref.load"]
    if len(sums) != 1 or len(ups) != 1 or any(_volatile(f, o) for o in loads):
        return None
    up, base = ups[0]
    if store is None:
        return (up, base) if f.defs.get(base) is None or f.defs[base].parent is not step else None
    if store.args[0] != up.res[0] or _volatile(f, store):
        return None
    if not _holds(f, store, base, step, step.ops.index(store)):
        return None
    load = f.defining(base, "memref.load")
    if load in loads:
        base = _held(f, store, step, step.ops.index(load)) or base
    return up, base


def _stepped_word(f, forms, base, by, truth, taken):
    """Whether byte ``base``, stepped by ``by`` where ``truth`` is ``taken``, is the high byte
    of a word sum, the carries it already holds counted with the step's."""
    step = [(truth, by if taken else -by)]
    terms, k = _joined(f, base, ())
    held = [(v, n) for v, n in terms if _truth(f, v)]
    ways = [([(base, 1)], 0, step)]
    ways += [([t for t in terms if t not in held], k, [*held, *step])] if held else []
    for rest, c, truths in ways:
        high, bits = _under(rest, c + (0 if taken else by), truths)
        for low in _carries(f, bits):
            if not forms.around(high, low) and _pairs(f, high, low, forms.lows(low)):
                return True
    return False


def _unbranch(f):
    """Run each step a carry branches to (:func:`_steps`) wherever its branch runs, adding
    or subtracting the carry in place of the one, where the carry is that of an add or
    subtract the stepped byte can be the high byte of."""
    done = 0
    while _unbranched(f, done + 1):
        done += 1


def _unbranched(f, done):
    """Make the first step :func:`_unbranch` can (the ``done`` th) unconditional; whether
    there is one."""
    forms = _Forms(f)
    for term, step, join, taken, passed in _steps(f):
        up = _stepped(f, term, step)
        if up is None:
            continue
        up, base = up
        k = next(f.const_of(a) for a in up.args if f.const_of(a) is not None)
        by = {1: 1, 255: -1}.get((k if up.name == "arith.addi" else -k) & 255)
        if by is None or not _stepped_word(f, forms, base, by, term.args[0], taken):
            continue
        kind = "add" if by > 0 else "sub"
        ops, picks, block = {}, {}, term.parent
        new = partial(f.kop, pc=term.pc, prefix=f"%s{done}.")
        bit = new(ops, "arith.extui", [term.args[0]], "i8")
        if not taken:
            one = new(ops, "arith.constant", [], "i8", props="value = 1 : i8")
            bit = new(ops, "arith.subi", [one, bit], "i8")
        up.name, up.args, up.props = f"arith.{kind}i", [base, bit], ""
        pick, args = partial(new, picks, "arith.select", prefix=f"%j{done}."), []
        for x, y in zip(step.ops[-1].args, passed):
            if x != y and (x, y) != (up.res[0], base):
                x = pick([term.args[0], *((x, y) if taken else (y, x))], f.types[x])
            args.append(x)
        jump = replace(term, name="cf.br", args=args, props="", succs=[join])
        jump.types = (tuple(f.types[a] for a in jump.args), ())
        block.ops[-1:] = [*ops.values(), *step.ops[:-1], *picks.values(), jump]
        for op in block.ops:
            op.parent = block
        f.blocks.remove(step)
        del f.block_of[step.name]
        after = f.block_of[join]
        if len(_enters(f, after)) == 1:
            sub = {a: v for (a, _), v in zip(after.args, args)}
            after.args, jump.args, jump.types = [], [], ((), ())
            f.substitute(sub)
        f.reindex()
        f.idom = f.dominators()
        return True
    return False


def _halves(f, word):
    """The bytes ``(high, low)`` word ``word`` is packed from, or None."""
    d = f.defining(word, "arith.ori")
    for up, low in (d.args, d.args[::-1]) if d else ():
        s, b = f.defining(up, "arith.shli"), f.defining(low, "arith.extui")
        a = s and f.const_of(s.args[1]) == 8 and f.defining(s.args[0], "arith.extui")
        if a and b:
            return a.args[0], b.args[0]
    return None


#: What :func:`hide` leaves of a word in memory: calls LLVM knows nothing of.
JOIN_CALL, HIGH_CALL, LOW_CALL = "__word", "__high", "__low"
#: Their types.
CALLS = {JOIN_CALL: ("i8, i8", "i16"), HIGH_CALL: ("i16", "i8"), LOW_CALL: ("i16", "i8")}


def hide(f):
    """Read each word joined of two bytes, and each byte of a word that is stored or written
    to a device, as a call: the word is then 16 bits that LLVM cannot take apart."""
    calls = {}
    for o in f.walk():
        if o.res and (got := _halves(f, o.res[0])):
            calls[id(o)] = o, JOIN_CALL, got
        at = {"memref.store": 0, "func.call": 1}.get(o.name)
        if at is not None and (at == 0 or o.prop("callee") == "@io_write"):
            if part := _part(f, o.args[at]):
                byte = f.defs[o.args[at]]
                calls[id(byte)] = byte, part[1], part[:1]
    for o, name, args in calls.values():
        o.name, o.args, o.props = "func.call", list(args), f"callee = @{name}"
        o.types = (tuple(f.types[a] for a in args), o.types[1])
    f.reindex()


def show(f):
    """Read the calls :func:`hide` made as the operations on bytes they stand for, and each
    truth value whose sign extension is added as subtracted."""
    for block in f.blocks:
        ops = []
        for k, o in enumerate(block.ops):
            name = (o.prop("callee") or "")[1:] if o.name == "func.call" else ""
            made = {}

            def new(kind, args, ty="i16", props="", at=(made, o, f"%h{block.name}.{k}.")):
                into, site, prefix = at
                return f.kop(into, "arith." + kind, args, ty, site.pc, props, prefix=prefix)

            for i, v in enumerate(o.args) if o.name == "arith.addi" else ():
                d = f.defining(v, "arith.extsi")
                if d and f.types[d.args[0]] == "i1":
                    bit = new("extui", [d.args[0]], f.types[v])
                    o.name, o.args = "arith.subi", [o.args[1 - i], bit]
                    break
            if name in CALLS:
                eight = new("constant", [], props="value = 8 : i16") if name != LOW_CALL else None
                if name == JOIN_CALL:
                    high, low = (new("extui", [a]) for a in o.args)
                    o.name, o.args = "arith.ori", [new("shli", [high, eight]), low]
                else:
                    word = o.args[0]
                    word = new("shrui", [word, eight]) if name == HIGH_CALL else word
                    o.name, o.args = "arith.trunci", [word]
                o.props = o.attrs = ""
                o.types = (tuple(f.types[a] for a in o.args), o.types[1])
            for x in (*made.values(), o):
                x.parent = block
                ops.append(x)
        block.ops = ops
    f.reindex()


def _part(f, v):
    """``(word, call)`` of the word whose high or low byte ``v`` is, or None."""
    d = f.defining(v, "arith.trunci")
    if d is None or f.types[d.args[0]] != "i16":
        return None
    s = f.defining(d.args[0], "arith.shrui")
    if s and f.const_of(s.args[1]) == 8:
        return s.args[0], HIGH_CALL
    return d.args[0], LOW_CALL


def _summed(f, join, store):
    """``(sum, word, byte)`` of the word sum of block ``join`` of a byte and the word whose high
    byte it reads where ``store`` writes and then writes back, nothing else reaching it."""
    load, found, at = None, None, _place(f, store)
    for o in join.ops[:-1]:
        same = o.name in STEPS and _place(f, o) == at
        if same and o.name == "memref.load" and load is None:
            load = o
        elif same and o.name == "memref.store":
            return found
        elif o.name in STEPS:
            if not _disjoint(f, o, store):
                return None
        elif o.name == "arith.addi" and load and f.types[o.res[0]] == "i16" and not found:
            for word, v in (o.args, o.args[::-1]):
                byte, pair = f.defining(v, "arith.extui"), _halves(f, word)
                if byte and pair and pair[0] == load.res[0]:
                    found = o, word, byte.args[0]
        elif not o.name.startswith(("arith.", "memref.")) and o.prop("callee") != "@io_write":
            return None
    return None


def _signed(f):
    """Add a byte sign-extended to a word whose high byte a branch on its sign steps down
    first (:func:`_steps`); how many."""
    done = 0
    for term, step, join, taken, passed in list(_steps(f)):
        up, store = _stepped(f, term, step), step.ops[-2] if len(step.ops) > 1 else None
        if up is None or store.name != "memref.store" or f.pred_counts()[join] != 2:
            continue
        found = _summed(f, f.block_of[join], store)
        if step.ops[-1].args != passed or found is None:
            continue
        total, word, byte = found
        sign = f.values(term.args[0], {byte: U})
        if sign is None or not np.all((sign == taken) == (U > 127)):
            continue
        if not np.all(f.values(up[0].res[0], {up[1]: U}) == (U - 1) & 255):
            continue
        ops, done = {}, done + 1
        new = f.kop(ops, "arith.extsi", [byte], "i16", total.pc, prefix=f"%e{done}.")
        total.args = [word, new]
        block, at = f.where[id(total)]
        block.ops[at:at] = ops.values()
        jump = replace(term, name="cf.br", args=passed, props="", succs=[join])
        jump.types = (tuple(f.types[a] for a in passed), ())
        term.parent.ops[-1] = jump
        f.blocks.remove(step)
        del f.block_of[step.name]
        f.reindex()
        f.idom = f.dominators()
    return done


def _overwritten(f):
    """Drop each store the next store to its byte overwrites with nothing reading between;
    how many."""
    dropped = 0
    for blk in f.blocks:
        last, keep = {}, []
        for op in blk.ops:
            if op.name == "memref.store":
                key = tuple(op.args[1:])
                if key in last and not _volatile(f, op):
                    keep.remove(last[key])
                    dropped += 1
                last = {k: o for k, o in last.items() if _disjoint(f, o, op)}
                last[key] = op
            elif op.name == "memref.load":
                last = {k: o for k, o in last.items() if _disjoint(f, o, op)}
            elif not op.name.startswith("arith.") and op.prop("callee") != "@io_write":
                last = {}
            keep.append(op)
        blk.ops = keep
    if dropped:
        f.reindex()
    return dropped


class _Words:
    """The word operations of one function and where they replace its byte values."""

    def __init__(self, f, compact):
        self.f, self.compact, self.counts = f, compact, Counter()
        self.before, self.changes, self.linked, self.ops = {}, {}, set(), {}
        self.site, self.halves, self.made, self.read, self.words = None, {}, {}, {}, set()
        self.forms = _Forms(f)
        self.count = 0

    def emit(self, kind, *args, ty="i16", props=""):
        """The result of a new operation of ``kind``."""
        made = self.made.setdefault((kind, args, ty, props), [])
        for site, new in made:
            if site is self.site or self.f.after(site, self.site):
                return new
        self.count += 1
        prefix = f"%w{self.count}."
        new = self.f.kop(self.ops, "arith." + kind, args, ty, self.site.pc, props, prefix=prefix)
        made.append((self.site, new))
        return new

    def const(self, value, ty="i16"):
        """A new constant."""
        return self.emit("constant", ty=ty, props=f"value = {value} : {ty}")

    def wide(self, v):
        """Byte or truth value ``v``, or an integer, as a word."""
        if isinstance(v, int):
            return self.const(v)
        return v if self.f.types.get(v) == "i16" else self.emit("extui", v)

    def pack(self, high, low):
        """The word of bytes ``high`` and ``low`` (values or integers)."""
        if isinstance(high, int) and isinstance(low, int):
            return self.const(high << 8 | low)
        if word := self.halved(high, low, self.site):
            return word
        if high == 0:
            return self.wide(low)
        if spread := self.spread(high, low):
            return spread
        word = self.emit("shli", self.wide(high), self.const(8))
        return word if low == 0 else self.emit("ori", word, self.wide(low))

    def spread(self, high, low):
        """The word of bytes ``high`` and ``low`` as the one byte both hold bits of
        shifted left, where they are that."""
        f, found = self.f, []
        for v in (v for v in (high, low) if isinstance(v, str)):
            _bits(f, v, found, [])
        if len(found) != 1 or found[0] in (high, low):
            return None
        top, bottom = (f.values(v, {found[0]: U}) if isinstance(v, str) else v for v in (high, low))
        for n in range(1, 8):
            if np.array_equal(np.broadcast_to(top << 8 | bottom, U.shape), U << n):
                self.counts["shl"] += 1
                return self.emit("shli", self.wide(found[0]), self.const(n))
        return None

    def halved(self, high, low, site):
        """The word whose high and low bytes ``high`` and ``low`` are read as by ``site``."""
        was = [self.changes.get(v, (None, None)) for v in (high, low)]
        if all(o and (o is site or self.f.after(o, site)) for o, _ in was):
            (word, top), (other, bottom) = (self.halves.get(new, (None, None)) for _, new in was)
            if word == other and top and not bottom:
                return word
        return None

    def byte(self, word, high):
        """The high or low byte of ``word``."""
        new = self.emit(
            "trunci", self.emit("shrui", word, self.const(8)) if high else word, ty="i8"
        )
        self.halves[new] = word, high
        return new

    def word(self, words, k):
        """The 16-bit sum of ``words`` and ``k`` (:func:`_pairs`)."""
        total, k = None, _signed16(k)
        self.count_word(words, k)
        if words[0][2] < 0:
            total, k = self.const(k), 0
        for high, low, n in words:
            word = self.pack(high or 0, low)
            total = word if total is None else self.emit("addi" if n > 0 else "subi", total, word)
        return self.emit("addi" if k > 0 else "subi", total, self.const(abs(k))) if k else total

    def count_word(self, words, k):
        """Count the operation on ``words`` and ``k`` once."""
        less = any(n < 0 for *_, n in words) or len(words) == 1 and _signed16(k) < 0
        self.words.add(("sub" if less else "add", _signed16(k), *words))

    def carries(self, bits):
        """``[(sum, lows)]`` of ``bits`` (:func:`_carries`) with the values computed as the low
        byte: the sums some value is computed as, else those taking no carry."""
        if bits not in self.read:
            got = [(low, self.forms.lows(low)) for low in _carries(self.f, bits)]
            self.read[bits] = [x for x in got if x[1]] or [
                x for x in got if not any(_truth(self.f, v) for v, _ in x[0].terms)
            ]
        return self.read[bits]

    def place(self, pairs):
        """Put the new operations before the site, each ``(value, new)`` of ``pairs`` read
        as its new value from there on."""
        self.before.setdefault(id(self.site), []).extend(self.ops.values())
        for v, new in pairs:
            self.changes[v] = self.site, new
            self.linked.add(v)
        self.ops = {}

    def split(self, high):
        """:class:`Sum` ``high`` with each term that is a sum as its operands, and each
        complement as what it inverts."""
        f, terms, k = self.f, [], high.k

        def add(v, n, deep):
            nonlocal k
            d = f.defs.get(v)
            if (c := f.const_of(v)) is not None:
                k += n * c
            elif d is not None and _complement(f, d) and not self.compact:
                k -= n
                add(next(a for a in d.args if f.const_of(a) is None), -n, deep)
            elif (
                deep
                and d is not None
                and d.name in SUMS
                and (not self.compact or len(f.users[v]) == 1)
            ):
                for a, m in zip(d.args, (n, n if d.name == "arith.addi" else -n)):
                    add(a, m, False)
            else:
                terms.append((v, n))

        for v, n in high.terms:
            add(v, n, True)
        return Sum(tuple(terms), k)

    def pairs(self, high, low, lows):
        """:func:`_pairs` of ``256 * high + low``, the terms of ``high`` as they are or as
        what they are sums of."""

        def near(h, l):
            return self.halved(h, l, self.site) is not None

        if self.forms.around(high, low):
            return None
        low = self.forms.ordered(low, lows)
        for h in (self.split(high), high):
            if (got := _pairs(self.f, h, low, bool(lows), near)) and (
                not self.compact or len(h.terms) == 2 and all(n > 0 for *_, n in got[0])
            ):
                return got
        return None

    def first(self, site, values):
        """The operation defining one of ``values`` that runs before all the others and
        ``site``, or None."""
        ops = [self.f.defs[v] for v in values]
        return next(
            (o for o in ops if all(o is p or self.f.after(o, p) for p in [*ops, site])), None
        )

    def link(self, site):
        """Make the byte ``site`` computes the high byte of a word sum, where a truth value it
        adds or subtracts, or all of them, are the carry of the sum computing the low byte;
        the truth values it takes otherwise."""
        f, r = self.f, site.res[0]
        terms, k = _joined(f, r, self.linked)
        truths = [t for t in terms if _truth(f, t[0])]
        for t in truths:
            if self.linking(site, *_under([x for x in terms if x is not t], k, [t])):
                return []
        whole, c = _joined(f, r, ())
        held = [t for t in whole if _truth(f, t[0])]
        if len(held) > 1:
            if self.linking(site, *_under([t for t in whole if t not in held], c, held)):
                return []
        return [g for g, _ in truths]

    def linking(self, site, high, bits):
        """:meth:`link` of ``site`` as :class:`Sum` ``high`` and ``bits`` (:func:`_under`);
        whether it did."""
        f, self.site = self.f, site
        for low, lows in self.carries(bits) if 0 < len(high.terms) <= 2 else ():
            if any(_depends(f, v, s) for v, _ in high.terms for s in lows):
                continue
            got = self.pairs(high, low, lows)
            if got is None:
                continue
            placed = self.join(site, [h for h, *_ in got[0] if h], lows)
            if not placed and not self.compact and all(n > 0 for _, n in low.terms):
                return False
            word = self.word(*got)
            done = [(site.res[0], self.byte(word, True))]
            self.place(done + [(v, self.byte(word, False)) for v in lows])
            return True
        return False

    def join(self, site, values, lows):
        """Take ``site`` as where the next word is computed, or the first of the values
        ``lows`` where what ``values`` are computed from can move up to it; whether the word
        is computed no later than every one of ``lows``."""
        f = self.f
        self.site, first = site, self.first(site, lows) if lows else None
        if first and not self.compact:
            self.site = first if _hoist(f, first, site, values) else site
        return first is None or self.site is first

    def shift(self, site):
        """Make the byte ``site`` joins of the bits of a word, or of two bytes, a byte of
        the word shifted, where the two bytes are a word: the other byte of that shift is
        computed too, or they are read beside each other or are a word's halves. The
        operations joining them, else none."""
        f, r = self.f, site.res[0]
        found, under = [], []
        _bits(f, r, found, under)
        kinds = [f.types[v] for v in found]
        env = {found[0]: U << 8 | V} if kinds == ["i16"] else dict(zip(found, (U, V)))
        if kinds not in (["i16"], ["i8", "i8"]) or (table := f.values(r, env)) is None:
            return []
        orders = (found, found[::-1]) if len(found) == 2 else (found * 2,)
        for (high, low), (p, q) in zip(orders, ((U, V), (V, U))):
            for n, name in product(range(1, 8), SHIFTS):
                top = name == SHIFTS[0]
                word = (p << 8 | q) << n >> 8 if top else (p << 8 | q) >> n
                if not np.array_equal(np.broadcast_to(table, word.shape), word & 255):
                    continue
                src, grid = (low, q << n) if top else (high, p >> n)
                other = _same(f, src, grid & 255) if len(found) == 2 else []
                near = len(found) == 1 or _adjacent(f, low, high) or _paired(f, high, low)
                if not other and not near and self.halved(high, low, site) is None:
                    continue
                self.join(site, found, other)
                whole = found[0] if len(found) == 1 else self.pack(high, low)
                new = self.emit(name[6:], whole, self.const(n))
                rest = [(o, self.byte(new, not top)) for o in other]
                self.place([(r, self.byte(new, top)), *rest])
                self.counts[name[6:9]] += 1
                return under
        return []

    def test(self, site):
        """Make the truth value ``site`` computes a test of a word sum, where it is the carry
        of bytes taking the carry of others, or else bit 8 of the sum of the bytes and truth
        value it tests."""
        f, t = self.f, site.res[0]
        self.site = site
        sums = [s for s in _carries(f, ((t, False),)) if any(_truth(f, v) for v, _ in s.terms)]
        for total in sums:
            truths = [x for x in total.terms if _truth(f, x[0])]
            high, bits = _under([x for x in total.terms if x not in truths], total.k, truths)
            for low, lows in self.carries(bits):
                got = self.pairs(high, low, lows)
                if not any(_truth(f, v) for v, _ in low.terms) and got and self.compare(t, *got):
                    return
        for total in sums:
            if self.ninth(t, total):
                return

    def compare(self, t, words, k):
        """Make truth value ``t`` the comparison that ``words + k`` (:func:`_pairs`) reaches
        65536 is; whether it is one."""
        signs, m = [n for *_, n in words], 0x10000 - k
        if signs == [1, -1] and m in (0, 1):
            pred, words = (6, words[::-1]) if m else (9, words)
        elif signs in ([1, 1], [-1, -1]) and m in (0x10000, -0xFFFF):
            pred = 6 if signs[0] > 0 else 9
        elif len(signs) == 1 and 0 <= signs[0] * m <= 0xFFFF:
            pred = 9 if signs[0] > 0 else 7
        else:
            return False
        self.count_word(words, k)
        args = [self.pack(high or 0, low) for high, low, _ in words]
        if len(args) == 1:
            args.append(self.const(signs[0] * m))
        elif signs[0] == signs[1]:
            args = [self.emit("addi", *args), args[0]]
        self.place([(t, self.emit("cmpi", *args, ty="i1", props=f"predicate = {pred} : i64"))])
        return True

    def ninth(self, t, low):
        """Make truth value ``t`` bit 8 of :class:`Sum` ``low``, or its inverse where that
        only adds, a comparison where a branch tests it, else a shift; whether it did."""
        f, neg = self.f, low.terms[0][1] < 0
        low = low.negated() if neg else low
        users = f.users.get(t, ())
        compare = f.types[t] == "i1" and any(u.name != "arith.extui" for u in users)
        lows = self.forms.lows(low)
        self.site = self.first(f.defs[t], [t, *lows])
        if self.site is None or self.linked.intersection(lows):
            return False
        if any(n < 0 and not _truth(f, v) for v, n in low.terms):
            return False
        if len(low.terms) == 1 and (neg or not lows):
            return False
        word = None
        for v, n in (*low.terms, *[(low.k, 1)] * bool(low.k)):
            kind = "addi" if n > 0 else "subi"
            word = self.wide(v) if word is None else self.emit(kind, word, self.wide(v))
        if compare:
            props = f"predicate = {7 if neg else 8} : i64"
            bit = self.emit("cmpi", word, self.const(255), ty="i1", props=props)
        else:
            bit = self.emit("shrui", word, self.const(8))
            bit = self.emit("xori", bit, self.const(1)) if neg else bit
            bit = self.emit("trunci", bit, ty=f.types[t])
        self.place([(t, bit), *((v, self.byte(word, False)) for v in lows)])
        return True

    def widen(self, g):
        """Make truth value ``g`` bit 8 of the sum it is the carry of, or its inverse."""
        d = self.f.defining(g, "arith.extui", "arith.trunci")
        if {g, *(d.args if d else ())} & self.linked:
            return
        for low in _carries(self.f, ((g, False),)):
            if self.ninth(g, low):
                return

    def apply(self):
        """Insert the new operations and read each changed value as its new one, and each
        new value as the same one computed before it."""
        f = self.f
        for block in f.blocks:
            new = []
            for site in block.ops:
                for op in [*self.before.get(id(site), ()), site]:
                    op.parent = block
                    for i, arg in enumerate(op.args):
                        if arg in self.changes and f.after(self.changes[arg][0], site):
                            op.args[i] = self.changes[arg][1]
                    new.append(op)
            block.ops = new
        f.reindex()
        seen, same = {}, {}
        for op in f.walk():
            op.args = [same.get(a, a) for a in op.args]
            if op.res and op.res[0].startswith("%w"):
                made = seen.setdefault((op.name, *op.args, op.props, f.types[op.res[0]]), [])
                first = next((o for o in made if f.after(o, op)), None)
                if first is None:
                    made.append(op)
                else:
                    same[op.res[0]] = first.res[0]
        f.reindex()


def recover(f, *, compact=False):
    """Link the byte operations of ``f`` a carry joins into word operations, each where
    its bytes are computed; ``compact`` keeps all but a chained addition as bytes."""
    if not compact:
        _unbranch(f)
    words, carries = _Words(f, compact), []
    for site in list(f.walk()):
        if site.name in JOIN:
            carries += words.link(site)
    under = set()
    for site in [] if compact else list(f.walk())[::-1]:
        if site.name == "arith.ori" and f.types[site.res[0]] == "i8" and id(site) not in under:
            under.update(words.shift(site))
    for site in [] if compact else list(f.walk()):
        if site.name in LOGIC and f.types[site.res[0]] == "i1":
            users = f.users.get(site.res[0], ())
            if not users or any(u.name not in LOGIC or f.types[u.res[0]] != "i1" for u in users):
                words.test(site)
    for g in [] if compact else dict.fromkeys(carries):
        words.widen(g)
    if words.before:
        words.apply()
    if not compact:
        _signed(f)
        words.counts["store"] = _overwritten(f)
    f.mod.idioms.update(words.counts + Counter(kind for kind, *_ in words.words))

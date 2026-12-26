"""Recover word arithmetic from the carries byte operations hand each other.

A carry is a truth value an operation reads as data. What it is the carry of is decided by
its values over every value of the bytes it tests (:func:`_fit`), not by how the test is
spelled: a carry out of ``a + b`` read by ``x + y + carry`` links them as ``(x:a) + (y:b)``.
"""

from collections import Counter
from dataclasses import dataclass, replace
from functools import cache, partial
from itertools import chain, product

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
#: What each kind of operation makes of byte operands and a carry, before truncation.
WIDE = {"add": lambda a, b, c: a + b + c, "sub": lambda a, b, c: a - b - c}


@dataclass
class Low:
    """The operation a carry leaves: operands (a value, or an integer constant), the carry
    in (a constant bit, or a truth value and whether it is inverted) and the sums it tests."""

    a: object
    b: object
    cin: object
    sums: tuple


def _near(k):
    """The byte constants an operation on constant ``k`` may be spelled with."""
    return k & 255, -k & 255, ~k & 255


def _whole(high, low):
    """Whether bytes ``high`` and ``low`` (values or integers) can be one word: both
    values, both constants, or ``low`` alone."""
    return high == 0 or isinstance(high, int) == isinstance(low, int)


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


def _reads(f, g, cut=None, through=False):
    """Each way of reading truth value ``g`` as a test of at most two bytes and a truth
    value (``cut``, or each test under ``g`` in turn), ``(bytes, truth, sums, constants)``:
    the bytes it compares, then the operands of their sums, then (``through``) of masks."""
    found, truths, sums, consts, tests, masks = [], [], [], {0, 1, 255}, [], []

    def leaf(v):
        into = truths if v == cut or _truth(f, v) else found
        if f.const_of(v) is not None:
            consts.update(_near(f.const_of(v)))
        elif v not in into and v not in sums:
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
    for _ in range(3):
        if 0 < len(found) <= 2 and len(truths) <= 1:
            yield tuple(found), truths[0] if truths else None, tuple(sums), consts
        was, found = found, []
        terms = {v: d.args for v in was if (d := f.defining(v, *SUMS))}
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


def _table(f, v, found, truth):
    """The values of ``v`` over every value of the bytes ``found`` and of ``truth``."""
    env = dict(zip(found, (U, V)))
    if truth is not None:
        env[truth] = C
    got = f.values(v, env)
    shape = (256, 256 if len(found) > 1 else 1, 2 if truth is not None else 1)
    return None if got is None else np.broadcast_to(got, shape)


@cache
def _outcome(kind, swap, flagged, ci, value):
    """The carry or borrow out of ``kind``, or with ``value`` its low byte, of ``U`` and ``V``
    (``swap``: of ``V`` and ``U``) and the carry in: ``ci``, or with ``flagged`` the truth
    value ``C``, inverted where ``ci``."""
    p, q = (V, U) if swap else (U, V)
    wide = WIDE[kind](p, q, (1 - C if ci else C) if flagged else ci)
    return wide & 255 if value else (wide > 255) | (wide < 0)


def _fits(
    kind, table, found, consts, flagged, value
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Each way ``table`` (:func:`_table` of ``found``) is the carry or borrow out of ``kind``
    or, with ``value``, its low byte: ``(operands, carry, negated)``, a missing operand the
    one of ``consts`` that fits, ``carry`` which of the truth value and its inverse (or 0, 1)."""
    for neg in (0,) if value else (0, 1):
        for swap in (False, True) if kind == "sub" else (False,):
            for ci in (0, 1):
                got = _outcome(kind, swap, flagged, ci, value)
                same = (got == (table ^ neg)).all(axis=(0, 2))
                ks = [k for k in np.flatnonzero(same) if k in consts]
                if same.all() if len(found) > 1 else len(ks):
                    ps = [*found, int(ks[0])][:2]
                    yield ps[::-1] if swap else ps, ci, neg


def _fit(*args):
    """The first of :func:`_fits`, or None."""
    return next(_fits(*args), None)


def _low(f, g, flip, kind):
    """The operation of ``kind`` whose carry truth value ``g`` (inverted with ``flip``) is."""
    for found, truth, sums, consts in _reads(f, g):
        table = _table(f, g, found, truth)
        if table is None:
            continue
        fit = _fit(kind, table ^ flip, found, consts, truth is not None, False)
        if fit and not fit[2]:
            (a, b), ci, _ = fit
            return Low(a, b, ci if truth is None else (truth, bool(ci)), sums)
    return None


def _joined(f, r, linked):
    """``(bytes, truths, constants)`` the byte ``r`` adds, subtracts or joins."""
    found, truths, consts = [], [], {0, 1, 255}

    def has(v, depth=0):
        if v in linked or f.const_of(v) is not None:
            return False
        if _truth(f, v):
            return True
        d = f.defining(v, *JOIN)
        return d is not None and depth < 3 and any(has(a, depth + 1) for a in d.args)

    def visit(v):
        if f.const_of(v) is not None:
            consts.update(_near(f.const_of(v)))
        elif _truth(f, v):
            truths.append(v)
        elif has(v):
            for a in f.defs[v].args:
                visit(a)
        else:
            found.append(v)

    if f.types.get(r) == "i8" and not _truth(f, r) and has(r):
        visit(r)
    return found, truths, consts


def _high(f, r, found, consts, g):
    """Each way byte ``r`` is the high byte of an operation taking truth value ``g`` as its
    carry: ``(kind, operands, flip)``."""
    table = _table(f, r, found, g)
    for kind in WIDE if table is not None else ():
        for fit in _fits(kind, table, found, consts, True, True):
            yield kind, fit[0], fit[1]


def _addresses(f, v):
    """Whether ``v``, or a sum or difference it is a term of, is a memory address."""
    users = f.users.get(v, ())
    return any(
        u.name.startswith("arith.index_cast") or u.name in SUMS and _addresses(f, u.res[0])
        for u in users
    )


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


def _sound(f, kind, high, low, lows):
    """Whether the bytes ``high`` over the operands of :class:`Low` ``low`` (reordered to
    suit) are words: distinct, whole (:func:`_whole`), a lone high byte read beside its low
    unless the low byte is computed (``lows``, :func:`_results`)."""
    for i, h in enumerate(high):
        if isinstance(h, str) and isinstance(high[1 - i], int) and not lows:
            lows = [low.a, low.b]
            if kind == "add" and not _paired(f, h, lows[i]):
                low.a, low.b = lows = lows[::-1]
            if not _paired(f, h, lows[i]):
                return False
    return all(
        (h != l or isinstance(h, int)) and _whole(h, l) for h, l in zip(high, (low.a, low.b))
    )


def _volatile(f, access):
    """Whether ``access`` may reach a volatile byte."""
    lo, hi = f.addr_iv(access)
    return bool(f.mod.mem.vol[lo : hi + 1].any())


def _results(f, kind, low):
    """The values holding the low byte of :class:`Low` ``low``'s operation."""
    env = {v: grid for v, grid in ((low.a, U), (low.b, V)) if isinstance(v, str)}
    a, b = (env.get(v, v) for v in (low.a, low.b))
    cin = low.cin
    if isinstance(cin, tuple):
        env[cin[0]] = C
        cin = 1 - C if cin[1] else C
    want = WIDE[kind](a, b, cin) & 255
    near = [u.res[0] for v in env for u in f.users.get(v, ()) if u.res]
    near += [u.res[0] for v in near for u in f.users.get(v, ()) if u.res]
    return [
        v
        for v in dict.fromkeys([*low.sums, *near])
        if f.types.get(v) == "i8"
        and f.defining(v, *SUMS)
        and (got := f.values(v, env)) is not None
        and np.all(got == want)
    ]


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


def _hoist(f, site, values):
    """Move what ``values`` are computed from after ``site`` in its block up to it, across
    writes that leave the bytes they read alone; False where they cannot move."""
    block, i = f.where[id(site)]
    need, moving, loads = {v for v in values if isinstance(v, str)}, [], []
    for op in reversed(block.ops[i:-1]):
        if need.intersection(op.res):
            if op is site or not op.name.startswith(("arith.", "memref.load")):
                return False
            if op.name == "memref.load":
                if _volatile(f, op):
                    return False
                loads.append(op)
            moving.append(op)
            need.update(op.args)
        elif op.name == "memref.store":
            if not all(_disjoint(f, op, load) for load in loads):
                return False
        elif loads and not op.name.startswith(("arith.", "memref.")):
            if op.prop("callee") != "@io_write":
                return False
    moved = {id(op) for op in moving}
    if any(
        v in f.defs and id(f.defs[v]) not in moved and not f.after(f.defs[v], site) for v in need
    ):
        return False
    block.ops[i:] = moving[::-1] + [op for op in block.ops[i:] if id(op) not in moved]
    for k, op in enumerate(block.ops):
        f.where[id(op)] = block, k
    return True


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


def _before(f, block):
    """The operations that run before the end of ``block`` on every path to it, last
    first, as far back as each block has one way in."""
    yield from block.ops[::-1]
    while f.pred_counts()[block.name] == 1:
        block = f.block_of[f.idom[block.name]]
        yield from block.ops[::-1]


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
    i = step.ops.index(store)
    for o in chain(step.ops[:i][::-1], _before(f, term.parent)):
        read = o.name == "memref.load" and o.res == [base] and o.args == store.args[1:]
        if read or o.name == "memref.store" and o.args == [base, *store.args[1:]]:
            return up, base
        calm = o.name.startswith(("arith.", "memref.load", "cf."))
        calm |= o.name == "memref.store" and _disjoint(f, o, store)
        if not calm and not (o.name == "func.call" and o.prop("callee") in IO):
            return None
    return None


def _unbranch(f):
    """Run each step a carry branches to (:func:`_steps`) wherever its branch runs, adding
    or subtracting the carry in place of the one, where the carry is that of an add or
    subtract the stepped byte can be the high byte of."""
    done = 0
    for term, step, join, taken, passed in list(_steps(f)):
        up = _stepped(f, term, step)
        if up is None:
            continue
        up, base = up
        table = f.values(up.res[0], {base: U})
        kind = next((k for k, s in (("add", 1), ("sub", -1)) if np.all(table == (U + s) & 255)), 0)
        low = kind and _low(f, term.args[0], int(not taken), kind)
        if not low or low.cin != 0 or not _sound(f, kind, [base, 0], low, _results(f, kind, low)):
            continue
        ops, picks, block, done = {}, {}, term.parent, done + 1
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
    if done:
        f.reindex()
        f.idom = f.dominators()


def _halves(f, word):
    """The bytes ``(high, low)`` word ``word`` is packed from, or None."""
    d = f.defining(word, "arith.ori")
    for up, low in (d.args, d.args[::-1]) if d else ():
        s, b = f.defining(up, "arith.shli"), f.defining(low, "arith.extui")
        a = s and f.const_of(s.args[1]) == 8 and f.defining(s.args[0], "arith.extui")
        if a and b:
            return a.args[0], b.args[0]
    return None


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
        return self.const(v) if isinstance(v, int) else self.emit("extui", v)

    def total(self, a, b):
        """The sum of bytes ``a`` and ``b`` (values or integers) as a word."""
        return self.wide(a) if b == 0 else self.emit("addi", self.wide(a), self.wide(b))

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

    def repack(self, site):
        """Read the word ``site`` packs of the two bytes of one word as that word, unless
        it is a pointer (:func:`_addresses`), which stays the pair its checks read."""
        f = self.f
        if _addresses(f, site.res[0]):
            return
        for low, up in (site.args, site.args[::-1]):
            a, s = f.defining(low, "arith.extui"), f.defining(up, "arith.shli")
            b = s and f.const_of(s.args[1]) == 8 and f.defining(s.args[0], "arith.extui")
            if a and b and (word := self.halved(b.args[0], a.args[0], site)):
                self.changes[site.res[0]] = site, word

    def byte(self, word, high):
        """The high or low byte of ``word``."""
        new = self.emit(
            "trunci", self.emit("shrui", word, self.const(8)) if high else word, ty="i8"
        )
        self.halves[new] = word, high
        return new

    def carried(self, kind, word, cin):
        """``word`` with the carry (:class:`Low`'s) added or subtracted."""
        if cin == 0:
            return word
        bit = self.const(1) if cin == 1 else self.wide(cin[0])
        if cin != 1 and cin[1]:
            bit = self.emit("subi", self.const(1), bit)
        return self.emit(kind + "i", word, bit)

    def word(self, kind, high, low):
        """The word operation of ``kind`` on the bytes ``high`` over :class:`Low` ``low``."""
        other, cin = (high[1], low.b), low.cin
        if all(isinstance(v, int) for v in (*other, cin)):
            total, cin = (other[0] << 8 | other[1]) + cin & 0xFFFF, 0
            if total > 0x7FFF:
                kind, total = "sub" if kind == "add" else "add", -total & 0xFFFF
            other = divmod(total, 256)
        self.words.add((kind, *high, low.a, low.b))
        word = self.emit(kind + "i", self.pack(high[0], low.a), self.pack(*other))
        return self.carried(kind, word, cin)

    def low(self, g, kind, flip):
        """``(low, results)`` of truth value ``g`` read as the carry (inverted with ``flip``)
        of ``kind``: a reading whose result is computed where one is, else one taking no
        carry; ``(None, ())`` otherwise."""
        if g not in self.read:
            kinds = ("add",) if self.compact else WIDE
            lows = {(k, i): _low(self.f, g, i, k) for k in kinds for i in (0, 1)}
            self.read[g] = {
                key: (low, _results(self.f, key[0], low))
                for key, low in lows.items()
                if low and low.cin in (0, 1)
            }
        got = self.read[g]
        low, lows = got.get((kind, flip), (None, ()))
        if low is None or (not lows and (low.cin or any(x for _, x in got.values()))):
            return None, ()
        return low, lows

    def place(self, pairs):
        """Put the new operations before the site, each ``(value, new)`` of ``pairs`` read
        as its new value from there on."""
        self.before.setdefault(id(self.site), []).extend(self.ops.values())
        for v, new in pairs:
            self.changes[v] = self.site, new
            self.linked.add(v)
        self.ops = {}

    def split(self, kind, high):
        """The two bytes a lone high operand is the sum or difference of."""
        f, (x, k) = self.f, high
        d = f.defining(x, f"arith.{kind}i") if isinstance(x, str) and k == 0 else None
        if d is None or self.compact and len(f.users[x]) != 1:
            return None if self.compact else high
        return list(d.args)

    def align(self, kind, high, low):
        """The high bytes of an addition in the order their low bytes are read beside."""
        f, (x, y), a, b = self.f, high, low.a, low.b

        def one(h, l):
            return _adjacent(f, l, h) or self.halved(h, l, self.site) is not None

        swap = (one(y, a) or one(x, b)) and not (one(x, a) or one(y, b))
        return [y, x] if swap and kind == "add" and not self.compact else high

    def first(self, site, values):
        """The operation defining one of ``values`` that runs before all the others and
        ``site``, or None."""
        ops = [self.f.defs[v] for v in values]
        return next(
            (o for o in ops if all(o is p or self.f.after(o, p) for p in [*ops, site])), None
        )

    def link(self, site):
        """Make the byte ``site`` computes the high byte of a word operation, where the
        truth value it takes is the carry of the operation computing the low byte; the
        truth values it takes otherwise."""
        f, r = self.f, site.res[0]
        found, truths, consts = _joined(f, r, self.linked)
        for g in truths if 0 < len(found) + len(truths) - 1 <= 2 else ():
            if self.linking(site, [*found, *(t for t in truths if t != g)], consts, g):
                return []
        return truths

    def linking(self, site, found, consts, g):
        """:meth:`link` of ``site`` taking the bytes ``found`` and the carry ``g``; whether
        it did."""
        f, r = self.f, site.res[0]
        for kind, high, flip in _high(f, r, found, consts, g):
            low, lows = self.low(g, kind, flip)
            if not low or any(_depends(f, v, s) for v in high if isinstance(v, str) for s in lows):
                continue
            high = self.split(kind, high)
            if not high or not _sound(f, kind, high, low, lows):
                continue
            high = self.align(kind, high, low)
            self.join(site, high, lows)
            word = self.word(kind, high, low)
            self.place([(r, self.byte(word, True)), *((v, self.byte(word, False)) for v in lows)])
            return True
        return False

    def join(self, site, values, lows):
        """Take ``site`` as where the next word is computed, or the first of the values
        ``lows`` where what ``values`` are computed from can move up to it."""
        f = self.f
        self.site, first = site, self.first(site, lows) if lows else None
        if first and not self.compact and f.where[id(first)][0] is f.where[id(site)][0]:
            self.site = first if _hoist(f, first, values) else site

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
        """Make the truth value ``site`` computes the carry or borrow of a word operation,
        where it is that of bytes taking the carry or borrow of others, or else bit 8 of
        the sum of the bytes and truth value it tests."""
        f, t = self.f, site.res[0]
        self.site = site
        for found, truth, _, consts in _reads(f, t):
            table = None if truth is None else _table(f, t, found, truth)
            fits = [
                (kind, *fit)
                for kind in (WIDE if table is not None else ())
                for fit in _fits(kind, table, found, consts, True, False)
            ]
            for kind, high, flip, neg in fits:
                low, lows = self.low(truth, kind, flip)
                if low and low.cin == 0 and _sound(f, kind, high, low, lows):
                    high = self.align(kind, high, low)
                    x, y = self.pack(high[0], low.a), self.pack(high[1], low.b)
                    args = (self.emit("addi", x, y), x) if kind == "add" else (x, y)
                    self.words.add((kind, *high, low.a, low.b))
                    props = f"predicate = {9 if neg else 6} : i64"
                    self.place([(t, self.emit("cmpi", *args, ty="i1", props=props))])
                    return
            for kind, high, flip, neg in fits:
                low = Low(*high, (truth, bool(flip)), ())
                if kind == "add" and self.ninth(t, low, neg):
                    return

    def ninth(self, t, low, neg):
        """Make truth value ``t`` (inverted with ``neg``) bit 8 of the sum :class:`Low`
        ``low`` adds, a comparison where a branch tests it, else a shift; whether it did."""
        f = self.f
        users = f.users.get(t, ())
        compare = f.types[t] == "i1" and any(u.name != "arith.extui" for u in users)
        lows = _results(f, "add", low)
        self.site = self.first(f.defs[t], [t, *lows])
        if self.site is None or not isinstance(low.a, str):
            return False
        if not lows and isinstance(low.b, int) and isinstance(low.cin, int):
            return False
        word = self.carried("add", self.total(low.a, low.b), low.cin)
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
        for flip in (0, 1):
            low = _low(self.f, g, flip, "add")
            if low and low.cin != 1 and self.ninth(g, low, flip):
                return

    def negative(self, site):
        """Subtract the truth value whose sign extension ``site`` adds."""
        f = self.f
        for i, v in enumerate(site.args):
            d = f.defining(v, "arith.extsi")
            if d and f.types[d.args[0]] == "i1" and f.types[site.res[0]] == "i8":
                self.site = site
                bit = self.emit("extui", d.args[0], ty="i8")
                self.before.setdefault(id(site), []).extend(self.ops.values())
                site.name, site.args, self.ops = "arith.subi", [site.args[1 - i], bit], {}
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


def _settle(f):
    """Read each choice between two values their own (in)equality decides, ``x != y ? x : y``,
    as the one it always takes."""
    same = {}
    for o in f.walk():
        d = f.defs.get(o.args[0]) if o.name == "arith.select" else None
        if d is None or d.name != "arith.cmpi" or d.int_prop("predicate") not in (0, 1):
            continue
        if set(d.args) == set(o.args[1:]):
            same[o.res[0]] = o.args[2 - d.int_prop("predicate")]
    if same:
        f.substitute(same)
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
    for site in [] if compact else list(f.walk()):
        if site.name == "arith.ori" and f.types[site.res[0]] == "i16":
            words.repack(site)
    for site in [] if compact else list(f.walk()):
        if site.name == "arith.addi":
            words.negative(site)
    if words.before:
        words.apply()
    if not compact:
        _settle(f)
        _signed(f)
        words.counts["store"] = _overwritten(f)
    f.mod.idioms.update(words.counts + Counter(kind for kind, *_ in words.words))

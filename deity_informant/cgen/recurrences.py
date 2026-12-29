"""Recover counted word updates and direction-controlled word steps."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace

from pycparser import c_ast as c
from wayward_eagle.c import flow, query as cq, stmt as cs

from . import cnodes as cn, lookaside


@dataclass
class _Scope:
    """Distinct, nonvolatile integer locals and known scalar storage."""

    counters: set
    words: set
    scalars: set
    cells: dict
    constants: set
    body: c.Compound
    uses: Counter

    @classmethod
    def of(cls, fn, scalars, aliases, constants):
        decls = [d for d in cq.walk(fn) if isinstance(d, c.Decl)]
        names = Counter(d.name for d in decls)
        addressed = cq.addressed(fn.body)
        own = [
            d
            for d in decls
            if names[d.name] == 1
            and d.name not in addressed
            and not d.storage
            and "volatile" not in d.quals
        ]
        return cls(
            {d.name for d in own if cn.is_byte(d.type)},
            {d.name for d in own if cq.spelled(d.type, "uint16_t")},
            scalars - names.keys(),
            {
                name: a["address"]
                for name, a in aliases.items()
                if name not in names and not a["indexed"]
            },
            constants - names.keys(),
            fn.body,
            Counter(n.name for n in cq.walk(fn.body) if isinstance(n, c.ID)),
        )


def _pair(expr):
    """A lossless join, without casts that truncate the shifted high byte."""
    if isinstance(expr, c.FuncCall) and cq.callee(expr) == lookaside.NEXT:
        base, index = expr.args.exprs
        if isinstance(base, c.ID) and cn.key(index) == cn.key(cn.const(0)):
            return tuple(cn.index(base, cn.const(k)) for k in (0, 1))
    if isinstance(expr, c.BinaryOp) and expr.op == "|":
        for low, up in ((expr.left, expr.right), (expr.right, expr.left)):
            if isinstance(up, c.BinaryOp) and (high := lookaside.shifted(up, "<<")):
                return tuple(p.expr if cn.cast_type(p) == "uint16_t" else p for p in (low, high))
    return None


def _invariant(rate, scope, changed):
    available = (scope.words | scope.counters | scope.scalars | scope.constants) - changed
    if isinstance(rate, c.ID):
        return rate.name in available
    if isinstance(rate, c.Constant):
        return rate.type == "int"
    pair = _pair(rate)
    return pair and all(isinstance(p, c.ID) and p.name in available for p in pair)


def _closed(expr, count, scope, changed):
    rate = expr.right
    if expr.op in ("<<", ">>") and cn.key(rate) == cn.key(cn.const(1)):
        valid = cn.binop("&&", count, cn.binop("<", count, cn.const(16)))
        shifted = cn.binop(expr.op, cn.cast("uint32_t", expr.left), count)
        return c.TernaryOp(valid, shifted, cn.const(0))
    if expr.op in ("+", "-") and _invariant(rate, scope, changed):
        trips = c.TernaryOp(count, count, cn.const(256))
        return cn.binop(expr.op, expr.left, cn.binop("*", cn.cast("uint32_t", rate), trips))
    return None


def _exit(test):
    tail = cs.block(test.iftrue)
    if not tail or not isinstance(tail[-1], (c.Break, c.Return)):
        return None
    if any(
        isinstance(st, (c.Label, c.Break, c.Continue, c.Case, c.Default))
        for st in cq.walk(test.iftrue)
        if st is not tail[-1]
    ):
        return None
    return tail[:-1] if isinstance(tail[-1], c.Break) else tail


def _dead(scope, test, name):
    """Every path leaving the loop must redefine the byte before reading it."""
    if scope.uses[name] == 2:
        return True
    cfg = flow.build(scope.body)
    sites = [i for i, node in enumerate(cfg.nodes) if node is test.cond]
    if len(sites) != 1 or len(cfg.succ[sites[0]]) != 2:
        return False
    pending = [cfg.succ[sites[0]][0]]
    seen = set()
    while pending:
        i = pending.pop()
        if i in seen:
            continue
        seen.add(i)
        st = cfg.nodes[i]
        target, _ = cn.definition(st)
        if st is not None and name in cq.reads(st):
            return False
        if target != name:
            pending.extend(cfg.succ[i])
    return True


def _updates(pair, value, upper, before, after, scope, test):
    """Stores before the exit survive. Back-edge-only bytes must die on exit."""
    stores = {cn.key(cn.assign(p, rhs)): p for p, rhs in zip(pair, (value, upper))}
    for st in before:
        if stores.pop(cn.key(st), None) is None:
            return False
    for st in after:
        p = stores.pop(cn.key(st), None)
        if (
            not isinstance(p, c.ID)
            or p.name not in scope.counters
            or not _dead(scope, test, p.name)
        ):
            return False
    return not stores


def _collapse(loop, scope):
    items = cs.block(loop.stmt)
    if any((loop.init, loop.cond, loop.next)) or len(items) not in (5, 6):
        return None
    word, *body = items
    name, expr = cn.definition(word)
    if (
        name not in scope.words
        or not isinstance(expr, c.BinaryOp)
        or not (pair := _pair(expr.left))
    ):
        return None
    if not isinstance(expr.left, c.FuncCall):
        if not all(
            isinstance(p, c.ID) and p.name in scope.counters | scope.scalars | scope.cells.keys()
            for p in pair
        ):
            return None
        if len({scope.cells.get(p.name, p.name) for p in pair}) != 2:
            return None
    test = next((st for st in body if isinstance(st, c.If)), None)
    if not test or test.iffalse or not isinstance(test.cond, c.BinaryOp):
        return None
    count = test.cond.left
    if not isinstance(count, c.ID) or count.name not in scope.counters:
        return None
    if (
        cn.key(test.cond) != cn.key(cn.binop("==", count, cn.const(1)))
        or (rest := _exit(test)) is None
    ):
        return None
    cut = body.index(test)
    before, after = body[:cut], body[cut + 1 :]
    step = cn.key(cn.assign(count, cn.binop("-", count, cn.const(1))))
    if not any(cn.key(st) == step for st in after):
        return None
    after = [st for st in after if cn.key(st) != step]
    value = cn.ident(name)
    upper = cn.binop(">>", value, cn.const(8))
    changed = {name, count.name}
    if len(items) == 6:
        if not before:
            return None
        temp, shift = cn.definition(before.pop(0))
        if (
            temp in changed
            or temp not in scope.words | scope.counters
            or cn.key(shift) != cn.key(upper)
        ):
            return None
        changed.add(temp)
        upper = cn.ident(temp)
    storage = cq.reads(expr.left)
    if storage & changed:
        return None
    if not _updates(pair, value, upper, before, after, scope, test):
        return None
    if not (result := _closed(expr, count, scope, changed | storage)):
        return None
    final = [] if _dead(scope, test, count.name) else [cn.assign(count, cn.const(1))]
    if isinstance(word, c.Decl):
        word.init = result
    else:
        word.rvalue = result
    return c.Compound([word, *body[:cut], *final, *rest])


def _arm(arm):
    items = cs.block(arm)
    if len(items) < 2:
        return None
    word, *stores = items
    if (
        not isinstance(word, c.Decl)
        or not cq.spelled(word.type, "uint16_t")
        or word.storage
        or word.quals
    ):
        return None
    expr = word.init
    if not isinstance(expr, c.BinaryOp) or expr.op not in ("+", "-"):
        return None
    if not isinstance(expr.left, c.FuncCall) or cq.callee(expr.left) != lookaside.READ:
        return None
    args = expr.left.args.exprs
    if len(args) != 2 or not all(isinstance(a, c.ID) for a in args):
        return None
    if not all(
        isinstance(st, c.Assignment)
        or isinstance(st, c.FuncCall)
        and cq.callee(st) == lookaside.WRITE
        for st in stores
    ):
        return None
    return word, c.Compound(stores)


def _shared(first, second):
    """Keep both sites on a common access, including implicit low/high reads."""
    out = deepcopy(first)
    pending = list(zip(cq.walk(out), cq.walk(second), strict=True))
    while pending:
        a, b = pending.pop()
        if not isinstance(b.coord, cn.Prov):
            continue
        at, other = cn.prov(a), b.coord
        extra = (other.access,) if other.access[0] else ()
        prior = (other.origin,) if other.origin else ()
        if cn.key(list(at.halves)) != cn.key(list(other.halves)):
            return None
        pending.extend(zip(at.halves, other.halves, strict=True))
        a.coord = replace(
            at,
            also=at.also + extra + other.also,
            companions=at.companions + prior + other.companions,
        )
    return out


def _sweep(test):
    """Pull the sign into the step when a branch only updates one word."""
    if not test.iffalse or not (left := _arm(test.iftrue)) or not (right := _arm(test.iffalse)):
        return None
    word, store = left
    a, b = word.init, right[0].init
    if a.op == b.op or cn.key(a.left) != cn.key(b.left) or cn.key(a.right) != cn.key(b.right):
        return None
    if cn.key(store) != cn.key(right[1], {right[0].name: word.name}):
        return None
    if word.name in cq.reads(test.cond) or any(
        isinstance(n, c.Assignment)
        or isinstance(n, c.FuncCall)
        and cq.callee(n) != lookaside.READ
        or isinstance(n, c.UnaryOp)
        and n.op in cq.INC_DEC
        for expr in (test.cond, a.right)
        for n in cq.walk(expr)
    ):
        return None
    shared = _shared(store, right[1])
    base = _shared(a.left, b.left)
    if shared is None or base is None:
        return None

    def delta(expr):
        if expr.op == "+":
            return expr.right
        return c.UnaryOp("-", cn.cast("uint16_t", expr.right))

    step = c.TernaryOp(test.cond, delta(a), delta(b))
    word.init = cn.binop("+", base, step)
    return c.Compound([word, *shared.block_items])


def recover(nodes, scalars, aliases=None, constants=frozenset()):
    """Only byte countdowns in locals can wrap from zero through all 256 steps."""
    for fn in nodes:
        if not isinstance(fn, c.FuncDef):
            continue
        fn.body = cq.replaced(fn.body, lambda st: _sweep(st) if isinstance(st, c.If) else None)
        loops = [st for st in cq.walk(fn.body) if isinstance(st, c.For)]
        if not loops:
            continue
        scope = _Scope.of(fn, scalars, aliases or {}, constants)
        for loop in reversed(loops):
            if block := _collapse(loop, scope):
                fn.body = cq.replaced(
                    fn.body, lambda st, src=loop, dst=block: dst if st is src else None
                )

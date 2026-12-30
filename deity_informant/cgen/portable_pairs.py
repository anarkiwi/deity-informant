"""Correlate SSA byte sources across control flow, including loop-carried words."""

from . import arithmetic


def _address(fn, op):
    if op.name == "func.call" and op.where.startswith('"tables:'):
        return op.prop("callee"), tuple(op.args)
    if op.name != "memref.load":
        return None
    data, index = op.args
    ref = fn.defs[data]
    obj = ref.prop("name")
    if fn.types[data] == "memref<1xi8>":
        return obj, ()
    if sub := fn.defining(index, "arith.subi"):
        if fn.const_of(sub.args[1]) is not None:
            index = sub.args[0]
    if cast := fn.defining(index, "arith.index_castui"):
        index = cast.args[0]
    addition = fn.defining(index, "arith.addi")
    return obj, tuple(addition.args) if addition else (index,)


def _loads(fn, low, high):
    a, b = (_address(fn, op) for op in (low, high))
    if not a or not b or a == b:
        return None
    shared = set(a[1]) & set(b[1])
    if len(shared) == 1 and len(a[1]) == len(b[1]) == 2:
        selector = next(iter(shared))
        if fn.const_of(selector) is None:
            return selector
    if all(fn.const_of(v) is not None for v in a[1] + b[1]):
        return "fixed"
    return None


def _inputs(index, name, a, b):
    fn = index.funcs[name]
    if (name, a) in index.params and (name, b) in index.params and name in index.private:
        i, j = index.params[name, a], index.params[name, b]
        return [(caller, op.args[i], op.args[j]) for caller, op in index.calls[name]]
    if a in fn.arg_src and b in fn.arg_src and fn.arg_block[a] is fn.arg_block[b]:
        edges = []
        for (u, i, c), (v, j, d) in zip(fn.arg_src[a], fn.arg_src[b], strict=True):
            if u is not v or c != d:
                return []
            edges.append((name, u.args[i], v.args[j]))
        return edges
    call = fn.defining(a, "func.call")
    if call and fn.defs.get(b) is call:
        target = call.prop("callee")[1:]
        i, j = call.res.index(a), call.res.index(b)
        return [(target, ret.args[i], ret.args[j]) for ret in index.returns[target]]
    return []


def sources(index, name, low, high):
    """Evidence for matching selectors, fixed accesses and slices of a single word.

    Each incoming edge contributes a pair. A graph containing only recursive
    forwarding and no terminal definition provides no evidence.
    """
    todo = [(name, low, high)]
    visited = set()
    evidence = []
    while todo:
        item = todo.pop()
        if item in visited:
            continue
        visited.add(item)
        owner, a, b = item
        if a == b:
            return []
        fn = index.funcs[owner]
        if edges := _inputs(index, owner, a, b):
            todo.extend(edges)
            continue
        x, y = fn.defs.get(a), fn.defs.get(b)
        if not x or not y:
            return []
        selector = _loads(fn, x, y)
        if selector is None:
            upper = arithmetic.word_part(fn, b)
            lower = fn.defining(a, "arith.trunci")
            if not (upper and lower and upper == (lower.args[0], arithmetic.HIGH_CALL)):
                return []
            selector = lower.args[0]
        evidence.append({"function": owner, "low": a, "high": b, "selector": selector})
    return evidence

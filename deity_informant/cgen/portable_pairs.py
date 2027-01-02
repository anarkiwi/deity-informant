"""Correlate SSA byte sources across control flow, including loop-carried words."""

from deity_informant_emitc import locations as locs
from . import arithmetic


def _address(fn, op):
    if op.name == "func.call" and locs.has(op.where, "tables"):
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


def _relative(fn, terms):
    """Separate the common unsigned selector from a constant displacement."""
    offset = 0
    selector = None
    for v in terms:
        if (n := fn.const_of(v)) is not None:
            offset += n
        elif selector is None:
            while cast := fn.defining(v, "arith.extui"):
                v = cast.args[0]
            selector = v
        else:
            return None, None
    return selector, offset


def _ranked_selector(fn, terms):
    """Undo the lane rank conversion to recover a base plus byte selector."""
    if len(terms) != 1 or not (shift := fn.defining(terms[0], "arith.shrui")):
        return None
    bits = fn.const_of(shift.args[1])
    if bits is None:
        return None
    delta = shift.args[0]
    if narrow := fn.defining(delta, "arith.trunci"):
        delta = narrow.args[0]
    relative = fn.defining(delta, "arith.addi")
    if not relative:
        return None
    address, _ = _relative(fn, relative.args)
    if address is None or not (addition := fn.defining(address, "arith.addi")):
        return None
    for base, index in (addition.args, addition.args[::-1]):
        word = fn.defining(base, "func.call")
        if word and locs.has(word.where, "words") and fn.defining(index, "arith.extui"):
            return index, fn.types[terms[0]], bits
    return None


def _loads(fn, low, high):
    a, b = (_address(fn, op) for op in (low, high))
    if not a or not b or a == b:
        return None
    if low.name == high.name == "memref.load" and low.args[1] == high.args[1]:
        index = low.args[1]
        return "fixed" if fn.const_of(index) is not None else index
    if a[0] != b[0] and (rank := _ranked_selector(fn, a[1])):
        if rank == _ranked_selector(fn, b[1]):
            return rank[0]
    x, dx = _relative(fn, a[1])
    y, dy = _relative(fn, b[1])
    if x is not None and x == y and (a[0] != b[0] or dx != dy):
        return x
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
        if any(index.tables.get(op, {}).get("kind") == "folded" for op in (x, y)):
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

"""Recover logical complements of byte flags across generated private calls."""

from collections import Counter, defaultdict

from pycparser import c_ast as c
from wayward_eagle.c import query as q, stmt

from . import indices, pointers


def _operand(node):
    if isinstance(node, c.BinaryOp) and node.op == "^":
        for bit, value in ((node.right, node.left), (node.left, node.right)):
            if isinstance(bit, c.Constant) and bit.type == "int" and bit.value == "1":
                return value
    return None


def _sources(nodes, funcs):
    """Every definition of each immutable byte, qualified by the containing function."""
    incoming = pointers.direct(nodes, funcs)
    for (name, index), param in indices.parameters(funcs, "uint8_t").items():
        if name in incoming and not param.quals:
            yield (name, param.name), [
                (caller, q.arguments(call)[index]) for caller, call in incoming[name]
            ]
    globals_ = {n.name for n in nodes if isinstance(n, c.Decl)}
    for name, fn in funcs.items():
        for var, decl in pointers.immutable(fn, "uint8_t").items():
            if var not in globals_:
                yield (name, var), [(name, decl.init)]


def _truth(node):
    return (
        isinstance(node, c.Constant)
        and node.value in ("0", "1")
        or isinstance(node, c.BinaryOp)
        and (node.op in stmt.COMPARISONS or node.op in ("&&", "||"))
        or isinstance(node, c.UnaryOp)
        and node.op == "!"
    )


def _flags(nodes, funcs):
    """Least fixed point of byte definitions with all sources proven zero or one."""
    dependents = defaultdict(list)
    pending = Counter()
    ready = []
    for key, sources in _sources(nodes, funcs):
        for caller, value in sources:
            if not _truth(value):
                pending[key] += 1
                if isinstance(value, c.ID):
                    dependents[caller, value.name].append(key)
        if not pending[key]:
            ready.append(key)
    proven = set()
    while ready:
        known = ready.pop()
        proven.add(known)
        for key in dependents[known]:
            pending[key] -= 1
            if not pending[key]:
                ready.append(key)
    return proven


def simplify(nodes):
    """Invert a proven flag with logical negation. Both operands promote to int."""
    funcs = {f.decl.name: f for f in nodes if isinstance(f, c.FuncDef)}
    sites = {
        name: [n for n in q.walk(f.body) if _operand(n) is not None] for name, f in funcs.items()
    }
    if not any(sites.values()):
        return
    flags = _flags(nodes, funcs)
    for name, targets in sites.items():
        changes = {}
        for node in targets:
            value = _operand(node)
            if isinstance(value, c.ID) and (name, value.name) in flags:
                changes[node] = c.UnaryOp("!", value)
            elif isinstance(value, c.BinaryOp) and _truth(value):
                changes[node] = stmt.negate(value)
        if changes:
            funcs[name].body = q.replaced(funcs[name].body, changes.get)

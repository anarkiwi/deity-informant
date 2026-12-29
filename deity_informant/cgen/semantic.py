"""Relate byte accesses to their word tables across local copies and helper calls."""

from collections import defaultdict, deque

from pycparser import c_ast as c

from . import cnodes as cn, cursorsteps, cursorviews, lookaside, wordviews

AT = "sequence_at"
MACROS = {
    **wordviews.MACROS,
    **cursorviews.MACROS,
    AT: "#define sequence_at(o, base, pos) (o[(uint16_t)((base) + (pos) - o##_ORG)])",
}


def _source(fn, expr):
    if isinstance(expr, c.ID):
        return fn, expr.name
    if not isinstance(expr, c.FuncCall):
        return None, None
    if isinstance(expr.coord, cn.Prov) and expr.coord.word_sources:
        return None, expr.coord.word_sources
    if getattr(expr.name, "name", None) in (
        lookaside.READ,
        lookaside.NEXT,
    ):
        table = expr.args.exprs[0]
        if isinstance(table, c.ID):
            return None, table.name
    return None, None


def _links(functions, entries):
    """Edges from possible values to the local variables receiving them."""
    params = {}
    for fn, body in functions.items():
        args = body.decl.type.args
        params[fn] = [p.name for p in args.params if isinstance(p, c.Decl)] if args else []
        if fn in entries:
            for name in params[fn]:
                yield (None, None), (fn, name)
    for fn, body in functions.items():
        for x in cn.walk(body.body):
            target, value = cn.definition(x)
            if value is not None:
                yield _source(fn, value), (fn, target)
            elif isinstance(x, c.Assignment) and isinstance(x.lvalue, c.ID):
                yield (None, None), (fn, x.lvalue.name)
            elif (
                isinstance(x, c.UnaryOp)
                and x.op in ("&", "++", "--", "p++", "p--")
                and isinstance(x.expr, c.ID)
            ):
                yield (None, None), (fn, x.expr.name)
            elif isinstance(x, c.FuncCall) and x.args and isinstance(x.name, c.ID):
                for name, arg in zip(params.get(x.name.name, ()), x.args.exprs):
                    yield _source(fn, arg), (x.name.name, name)


def _tables(functions, entries):
    """Propagate a unique source or ambiguity to a fixed point, including cycles."""
    edges = defaultdict(set)
    for src, dest in _links(functions, entries):
        edges[src].add(dest)
    defined = set().union(*edges.values())
    values = {
        src: src[1] if src[0] is None else None
        for src in edges
        if src[0] is None or src not in defined
    }
    pending = deque(values)
    while pending:
        src = pending.popleft()
        for dest in edges.get(src, ()):
            value = values[src]
            if dest in values:
                if values[dest] is None or values[dest] == value:
                    continue
                value = None
            values[dest] = value
            pending.append(dest)
    return values


def _reads(fn, body, tables):
    for call in cn.walk(body.body):
        if not isinstance(call, c.FuncCall) or not isinstance(call.name, c.ID):
            continue
        args = call.args.exprs if call.args else ()
        if call.name.name == cursorviews.NEXT:
            bases = args[1:2]
        elif call.name.name == lookaside.DATA:
            address = args[1]
            if not isinstance(address, c.BinaryOp) or address.op != "+":
                continue
            bases = [address.left, address.right]
        else:
            continue
        sources = [
            name if owner is None else tables.get((owner, name))
            for owner, name in (_source(fn, x) for x in bases)
        ]
        matches = [i for i, v in enumerate(sources) if v]
        source = sources[matches[0]] if len(matches) == 1 else None
        if source and len(bases) == 2:
            i = matches[0]
            call.name.name = AT
            args[1:] = [bases[i], bases[1 - i]]
        yield {
            "function": fn,
            "object": args[0].name,
            "table": source,
            "recovered": bool(source),
            "reason": "unique" if source else "ambiguous" if matches else "unknown",
        }


def recover(nodes, entries, pairs=(), aliases=None):
    """Keep decisions with the generated representation, independent of reporting."""
    nodes, words = wordviews.recover(nodes, pairs)
    nodes, cursors = cursorviews.recover(nodes)
    functions = {n.decl.name: n for n in nodes if isinstance(n, c.FuncDef)}
    tables = _tables(functions, entries)
    reads = [row for fn, body in functions.items() for row in _reads(fn, body, tables)]
    steps = [row for body in functions.values() for row in cursorsteps.recover(body, AT, aliases)]
    return nodes, {"words": words, "cursors": cursors, "tables": reads, "position_reads": steps}

"""Relate byte accesses to their word tables across local copies and helper calls."""

from collections import defaultdict, deque
from dataclasses import dataclass

from pycparser import c_ast as c
from wayward_eagle.c import flow, query, text

from . import cnodes as cn, cursorsteps, cursorviews, lookaside, wordviews

AT = "sequence_at"
INDEXED = "indexed_at"
STATE = "state_at"
LOOKUP = "lookup_at"
STORAGE = {
    "lookup": LOOKUP,
    "state": STATE,
    "store": "store_at",
    "cell": "cell_at",
    "shared": "shared_at",
    "object": "object_at",
}
ACCESSORS = (AT, INDEXED, *STORAGE.values())
MACROS = {
    **wordviews.MACROS,
    **cursorviews.MACROS,
    **{
        name: f"#define {name}(o, base, pos) (o[(uint16_t)((base) + (pos) - o##_ORG)])"
        for name in ACCESSORS
    },
}


@dataclass(frozen=True)
class _Base:
    """A word producer, identified by definition site for dynamic expressions."""

    kind: str
    owner: str
    value: c.Node


def _base_kind(expr):
    """An address may include displacements from a named word or relocated origin."""
    if isinstance(expr.coord, cn.Prov) and expr.coord.word_kind:
        return expr.coord.word_kind
    if isinstance(expr, c.BinaryOp) and expr.op == "+":
        for term in (expr.left, expr.right):
            if _base_kind(term) in ("fixed", "relocated", "displaced"):
                return "displaced"
    return None


def _source(fn, expr):
    if expr is None:
        return None, None
    if isinstance(expr.coord, cn.Prov) and expr.coord.word_sources:
        return None, expr.coord.word_sources
    if isinstance(expr, c.BinaryOp) and expr.op == "+":
        for term, offset in ((expr.left, expr.right), (expr.right, expr.left)):
            if (
                isinstance(term.coord, cn.Prov)
                and term.coord.word_sources
                and _base_kind(offset) == "fixed"
            ):
                return None, (*term.coord.word_sources, text(offset))
    if kind := _base_kind(expr):
        return None, _Base(kind, fn, expr)
    if isinstance(expr, c.ID):
        return fn, expr
    if not isinstance(expr, c.FuncCall):
        return None, None
    if getattr(expr.name, "name", None) in (
        lookaside.READ,
        lookaside.NEXT,
    ):
        table = expr.args.exprs[0]
        if isinstance(table, c.ID):
            return None, table.name
    return None, None


def _reaching(body, parameters):
    """Incoming sources at each use of an unaliased automatic word."""
    fn = body.decl.name
    _, own_decls = cn.local_decls(body)
    own = {
        d.name
        for d in own_decls
        if query.spelled(d.type, "uint16_t") or query.spelled(d.type, "int")
    }
    if not own:
        return
    cfg = flow.build(body.body)
    defs = defaultdict(int)
    sources = []
    gen = [0] * len(cfg.nodes)
    writes = [set() for _ in gen]
    for i in cfg.order:
        st = cfg.nodes[i]
        target, value = cn.definition(st)
        if i == cfg.entry:
            writes[i] = own
        elif st is not None:
            writes[i] = (query.writes(st) | {target}) & own
        for name in writes[i]:
            if i == cfg.entry and name in parameters:
                src = fn, name
            else:
                src = _source(fn, value if name == target else None)
            bit = 1 << len(sources)
            defs[name] |= bit
            gen[i] |= bit
            sources.append(src)
    kill = [sum(defs[v] for v in changed) for changed in writes]
    into, _ = flow.solve(cfg, gen, kill)
    for i in cfg.order:
        if cfg.nodes[i] is None:
            continue
        for node in query.walk(cfg.nodes[i]):
            if isinstance(node, c.ID) and node.name in own:
                if node.name in writes[i]:
                    yield (None, None), (fn, node)
                else:
                    for bit in flow.bits(into[i] & defs[node.name]):
                        yield sources[bit], (fn, node)


def _links(functions, entries):
    """Edges from reaching definitions to uses and from actuals to formals."""
    params = {fn: [p.name for p in flow.parameters(body)] for fn, body in functions.items()}
    for fn, body in functions.items():
        if fn in entries:
            for name in params[fn]:
                yield (None, None), (fn, name)
        yield from _reaching(body, params[fn])
        for call in query.calls(body.body):
            callee = query.callee(call)
            for name, arg in zip(params.get(callee, ()), query.arguments(call)):
                yield _source(fn, arg), (callee, name)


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


def _reads(fn, body, tables, lanes, arrays):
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
        kind = "table" if source else None
        if isinstance(source, _Base):
            kind = source.kind
            source = (source.owner, text(source.value))
        if source and lanes and call in lanes and lanes[call].paired:
            kind, source = "table", lanes[call].name
        storage = arrays.get(args[0]) if source and kind != "table" else None
        if source and len(bases) == 2:
            i = matches[0]
            if storage:
                call.name.name = STORAGE[storage.get("kind", "state")]
            else:
                call.name.name = AT if kind == "table" else INDEXED
            args[1:] = [bases[i], bases[1 - i]]
        yield {
            "function": fn,
            "object": args[0].name,
            **cn.view_identity(args[0]),
            **({"storage": storage} if storage else {}),
            "table": source,
            "kind": kind,
            "recovered": bool(source),
            "reason": "unique" if source else "ambiguous" if matches else "unknown",
        }


def recover(
    nodes,
    entries,
    pairs=(),
    aliases=None,
    *,
    scalars=(),
    lanes=None,
    arrays=None,
    byte_sources=None,
    result_types=None,
):
    """Keep decisions with the generated representation, independent of reporting."""
    nodes, words = wordviews.recover(
        nodes,
        pairs,
        entries,
        scalars=scalars,
        lanes=lanes,
        result_types=result_types,
        byte_sources=byte_sources,
    )
    nodes, cursors = cursorviews.recover(nodes)
    functions = {n.decl.name: n for n in nodes if isinstance(n, c.FuncDef)}
    tables = _tables(functions, entries)
    reads = [
        row
        for fn, body in functions.items()
        for row in _reads(fn, body, tables, lanes, arrays or {})
    ]
    steps = [row for body in functions.values() for row in cursorsteps.recover(body, AT, aliases)]
    return nodes, {"words": words, "cursors": cursors, "tables": reads, "position_reads": steps}

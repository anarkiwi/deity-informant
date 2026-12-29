"""Join bytes already read from matching entries without moving their loads."""

from collections import Counter, defaultdict
from dataclasses import replace

from pycparser import c_ast as c
from wayward_eagle.c import flow, query as cq, text

from . import cnodes as cn, lookaside

JOIN = "word_join"


def spelled(low, high):
    """The bytewise expression of a word assembled from two evaluated bytes."""
    return f"(((uint16_t)({high}) << 8) | ({low}))"


MACROS = {JOIN: f"#define {JOIN}(lo, hi) {spelled('lo', 'hi')}"}


def _byte(node):
    return node.expr if cn.cast_type(node) in ("uint8_t", "uint16_t") else node


def join(node):
    """Operands in low, high order for a byte join."""
    if isinstance(node, c.BinaryOp) and node.op == "|":
        for up, low in ((node.left, node.right), (node.right, node.left)):
            if not isinstance(up, c.BinaryOp) or not (high := lookaside.shifted(up, "<<")):
                continue
            if isinstance(_byte(low), c.ID) or isinstance(_byte(high), c.ID):
                return low, high
    return None


def _locals(fn):
    """Own unaliased integer names, excluding shadowed declarations."""
    decls = [d for d in cq.walk(fn) if isinstance(d, c.Decl)]
    counts = Counter(d.name for d in decls)
    return {
        d.name
        for d in decls
        if counts[d.name] == 1
        and not d.storage
        and "volatile" not in d.quals
        and (cn.is_byte(d.type) or cq.spelled(d.type, "uint16_t"))
    } - cq.addressed(fn.body)


def _source(expr, own):
    """An element whose index depends only on local scalar values."""
    at = _byte(expr)
    if lookaside.element(at) and cq.reads(at.subscript) <= own:
        if not any(
            isinstance(x, (c.ArrayRef, c.StructRef))
            or isinstance(x, c.UnaryOp)
            and x.op in {"*", "&", *cq.INC_DEC}
            for x in cq.walk(at.subscript)
        ):
            return at
    return None


def _available(cfg, own):
    """Must-reaching byte definitions, killed by writing the byte or its index.

    Copies acquire their source's index dependencies once its definition reaches
    them on every path. The original read may have been overwritten in memory.
    """
    changed = [cq.writes(st) if st is not None else set() for st in cfg.nodes]
    held, pending = {}, {}
    for i in cfg.order:
        name, expr = cn.definition(cfg.nodes[i])
        if name in own:
            changed[i].add(name)
        if name not in own or expr is None:
            continue
        if isinstance(_byte(expr), c.ID):
            pending[i] = name, _byte(expr).name
        elif (at := _source(expr, own)) and name not in cq.reads(at.subscript):
            held[i] = name, at
    while True:
        defs, stop = defaultdict(int), defaultdict(int)
        gen = [0] * len(cfg.nodes)
        for i, (name, at) in held.items():
            gen[i] = 1 << i
            defs[name] |= gen[i]
            for dep in {name} | cq.reads(at.subscript):
                stop[dep] |= gen[i]
        kill = [0] * len(cfg.nodes)
        for i, names in enumerate(changed):
            for name in names:
                kill[i] |= stop[name]
        into, _ = flow.solve(cfg, gen, kill, universe=sum(gen))
        additions = {}
        for i, (name, source) in pending.items():
            if mask := into[i] & defs[source]:
                at = held[mask.bit_length() - 1][1]
                if name not in cq.reads(at.subscript):
                    additions[i] = name, at
        if not additions:
            return {i: at for i, (_, at) in held.items()}, defs, into, changed
        held.update(additions)
        for i in additions:
            del pending[i]


def _evidence(operand, at):
    coord = at.name.coord if at is not None else None
    pcs = ()
    if isinstance(coord, cn.Prov):
        pcs = coord.origin.pcs if coord.origin else coord.access[0]
    return {
        "temporary": operand.name if isinstance(operand, c.ID) else None,
        "pcs": [int(pc) for pc in pcs if pc is not None],
        "index": text(at.subscript) if at is not None else None,
    }


def _recover(fn, candidates, rows, pairs):
    cfg, own = flow.build(fn.body), _locals(fn)
    held, defs, into, changed = _available(cfg, own)
    replacements = {}

    def origin(x, vertex):
        if isinstance(x, c.ID):
            return held.get((into[vertex] & defs[x.name]).bit_length() - 1)
        return _source(x, own)

    for i, st in enumerate(cfg.nodes):
        if st is None:
            continue
        for node in cq.walk(st):
            if node not in candidates:
                continue
            low, high = join(node)
            a, b = _byte(low), _byte(high)
            lo, hi = origin(a, i), origin(b, i)
            pair = (getattr(a, "name", None), getattr(b, "name", None))
            scalar = (
                isinstance(a, c.ID)
                and isinstance(b, c.ID)
                and pair in pairs
                and not own.intersection(pair)
            )
            reason = ""
            if candidates[node] > 1:
                reason = "shared expression"
            elif scalar:
                if changed[i].intersection(pair):
                    reason = "write at join"
            elif lo is None or hi is None:
                reason = "missing array origin"
            elif lo.name.name == hi.name.name or cn.key(lo.subscript) != cn.key(hi.subscript):
                reason = "different entries"
            elif changed[i] & (cq.reads(node) | cq.reads(lo.subscript)):
                reason = "write at join"
            rows.append(
                {
                    "function": fn.decl.name,
                    "recovered": not reason,
                    "reason": reason,
                    "low": pair[0] if scalar else lo.name.name if lo else None,
                    "high": pair[1] if scalar else hi.name.name if hi else None,
                    "index": text(lo.subscript) if not scalar and not reason else None,
                    "evidence": {"low": _evidence(a, lo), "high": _evidence(b, hi)},
                }
            )
            if not reason:
                result = cn.call(JOIN, low, b if cn.cast_type(high) == "uint16_t" else high)
                sources = pair if scalar else (lo.name.name, hi.name.name)
                result.coord = replace(cn.prov(node), word_sources=sources)
                replacements[node] = result
    return cq.replaced(fn, replacements.get) if replacements else fn


def recover(nodes, pairs=()):
    """Return rewritten functions and evidence for every fragmented join."""
    out, rows = [], []
    for fn in nodes:
        if isinstance(fn, c.FuncDef):
            candidates = Counter(n for n in cq.walk(fn.body) if join(n))
            if candidates:
                fn = _recover(fn, candidates, rows, pairs)
        out.append(fn)
    return out, rows

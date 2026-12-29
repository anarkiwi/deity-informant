"""Recover paired loads and range-proven byte compositions in evaluation order."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import cache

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


@dataclass(frozen=True)
class _Origin:
    name: str
    subscript: c.Node
    coord: object
    row: str | None = None

    def matches(self, high, held):
        if self.row != high.row or (self.row and not held):
            return False
        if self.name != high.name:
            return cn.key(self.subscript) == cn.key(high.subscript)
        return (
            held
            and not self.row
            and lookaside._follows((self.name, self.subscript), (high.name, high.subscript))
        )


def _source(expr, own):
    """An element or row field indexed only by local scalar values."""
    at = _byte(expr)
    if lookaside.element(at):
        origin = _Origin(at.name.name, at.subscript, at.name.coord)
    elif isinstance(at, c.StructRef) and at.type == "->" and isinstance(at.name, c.FuncCall):
        call = at.name
        if not isinstance(call.coord, cn.Prov) or len(call.coord.halves) != 1:
            return None
        row = call.name.name
        if row == lookaside.ROW:
            row = call.args.exprs[0].name
        origin = _Origin(
            f"{row}.{at.field.name}", call.args.exprs[-1], call.coord.halves[0].coord, row
        )
    else:
        return None
    if cq.reads(origin.subscript) <= own and not any(
        isinstance(x, (c.ArrayRef, c.StructRef, c.FuncCall, c.Assignment))
        or isinstance(x, c.UnaryOp)
        and x.op in {"*", "&", *cq.INC_DEC}
        for x in cq.walk(origin.subscript)
    ):
        return origin
    return None


@dataclass(frozen=True)
class _Parameter:
    position: int


def _dependencies(at):
    return cq.reads(at.subscript) if isinstance(at, _Origin) else set()


def _available(cfg, own, parameters):
    """Must-reaching byte definitions, killed by writing the byte or its index.

    Copies acquire their source's index dependencies once its definition reaches
    them on every path. The original read may have been overwritten in memory.
    """
    changed = [cq.writes(st) if st is not None else set() for st in cfg.nodes]
    held = {
        len(cfg.nodes) + i: (p.name, _Parameter(i))
        for i, p in enumerate(parameters)
        if p.name in own and cn.is_byte(p.type)
    }
    pending = {}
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
            bit = 1 << i
            gen[cfg.entry if i >= len(gen) else i] |= bit
            defs[name] |= bit
            for dep in {name} | _dependencies(at):
                stop[dep] |= bit
        kill = [0] * len(cfg.nodes)
        for i, names in enumerate(changed):
            for name in names:
                kill[i] |= stop[name]
        into, _ = flow.solve(cfg, gen, kill, universe=sum(gen))
        additions = {}
        for i, (name, source) in pending.items():
            if mask := into[i] & defs[source]:
                at = held[mask.bit_length() - 1][1]
                if name not in _dependencies(at):
                    additions[i] = name, at
        if not additions:
            return {i: at for i, (_, at) in held.items()}, defs, into, changed
        held.update(additions)
        for i in additions:
            del pending[i]


def _evidence(operand, at):
    coord = at.coord if at is not None else None
    pcs = ()
    if isinstance(coord, cn.Prov):
        pcs = coord.origin.pcs if coord.origin else coord.access[0]
    return {
        "temporary": operand.name if isinstance(operand, c.ID) else None,
        "pcs": [int(pc) for pc in pcs if pc is not None],
        "index": text(at.subscript) if at is not None else None,
    }


def _analyse(fn):
    cfg = flow.build(fn.body)
    _, own_decls = cn.local_decls(fn)
    own = {d.name for d in own_decls if cn.is_byte(d.type) or cq.spelled(d.type, "uint16_t")}
    held, defs, into, changed = _available(cfg, own, flow.parameters(fn))
    calls = defaultdict(list)
    for i in cfg.order:
        if (st := cfg.nodes[i]) is not None:
            for call in cq.calls(st):
                calls[cq.callee(call)].append((i, cq.arguments(call)))

    def origin(x, vertex):
        if isinstance(x, c.ID):
            return held.get((into[vertex] & defs[x.name]).bit_length() - 1)
        return _source(x, own)

    def operands(low, high, vertex, pairs):
        x, y = _byte(low), _byte(high)
        return x, y, origin(x, vertex), origin(y, vertex), _scalar_pair(x, y, pairs, own)

    return cfg, changed, operands, calls


def _scalar_pair(x, y, pairs, own):
    if isinstance(x, c.ID) and isinstance(y, c.ID):
        pair = x.name, y.name
        if pair in pairs and not own.intersection(pair):
            return pair
    return None


def _arguments(analysis, callee, a, b, pairs):
    """Origins at each reachable call, keeping the two argument positions correlated."""
    _, changed, operands, calls = analysis
    for i, args in calls[callee]:
        if max(a, b) >= len(args):
            yield None
            return
        x, y, lo, hi, scalar = operands(args[a], args[b], i, pairs)
        if changed[i] & (cq.reads(x) | cq.reads(y) | _dependencies(lo) | _dependencies(hi)):
            yield None
        elif isinstance(lo, _Parameter) and isinstance(hi, _Parameter):
            yield lo, hi
        elif isinstance(lo, _Origin) and isinstance(hi, _Origin):
            held = isinstance(x, c.ID) and isinstance(y, c.ID)
            yield (lo.name, hi.name) if lo.matches(hi, held) else None
        else:
            yield scalar


def _pair_sources(nodes, entries, analyse, pairs):
    """Follow ordered argument pairs back to matching loads on every incoming edge."""
    callers = defaultdict(set)
    helpers = set()
    exposed = set(entries)
    for fn in nodes:
        if not isinstance(fn, c.FuncDef):
            exposed.update(cq.reads(fn))
            continue
        if "static" in fn.decl.storage:
            helpers.add(fn.decl.name)
        exposed.update(cq.reads(fn.body))
        for call in cq.calls(fn.body):
            callers[cq.callee(call)].add(fn)
    helpers.difference_update(exposed)

    @cache
    def resolve(name, low, high):
        pending = [(name, low, high)]
        seen = set()
        source = None
        while pending:
            edge = pending.pop()
            if edge in seen:
                continue
            seen.add(edge)
            callee, a, b = edge
            if a == b or callee not in helpers or not callers[callee]:
                return None
            for fn in callers[callee]:
                for pair in _arguments(analyse(fn), callee, a, b, pairs):
                    if pair is None:
                        return None
                    if isinstance(pair[0], _Parameter):
                        pending.append((fn.decl.name, pair[0].position, pair[1].position))
                    elif source is None:
                        source = pair
                    elif source != pair:
                        return None
        return source

    return resolve


def _recover(fn, candidates, rows, pairs, analyse, resolve):
    cfg, changed, operands, _ = analyse(fn)
    replacements = {}
    for i, st in enumerate(cfg.nodes):
        if st is None:
            continue
        for node in cq.walk(st):
            if node not in candidates:
                continue
            low, high = join(node)
            a, b, lo, hi, sources = operands(low, high, i, pairs)
            if isinstance(lo, _Parameter) and isinstance(hi, _Parameter):
                sources = resolve(fn.decl.name, lo.position, hi.position)
            lo, hi = (at if isinstance(at, _Origin) else None for at in (lo, hi))
            reason = ""
            if candidates[node] > 1:
                reason = "shared expression"
            elif sources:
                if changed[i] & cq.reads(node):
                    reason = "write at join"
            elif lo is None or hi is None:
                reason = "missing array origin"
            elif not lo.matches(hi, isinstance(a, c.ID) and isinstance(b, c.ID)):
                reason = "different entries"
            elif changed[i] & (cq.reads(node) | cq.reads(lo.subscript)):
                reason = "write at join"
            computed = bool(
                reason and isinstance(node.coord, cn.Prov) and node.coord.word_kind == "computed"
            )
            recovered = computed or not reason
            rows.append(
                {
                    "function": fn.decl.name,
                    "recovered": recovered,
                    "reason": "" if recovered else reason,
                    "pair_rejection": reason,
                    "low": sources[0] if sources else lo.name if lo else None,
                    "high": sources[1] if sources else hi.name if hi else None,
                    "index": text(lo.subscript) if not (sources or reason) else None,
                    "computed": computed,
                    "evidence": {"low": _evidence(a, lo), "high": _evidence(b, hi)},
                }
            )
            if recovered:
                result = cn.call(JOIN, low, b if cn.cast_type(high) == "uint16_t" else high)
                sources = None if computed else sources or (lo.name, hi.name)
                result.coord = replace(cn.prov(node), word_sources=sources)
                replacements[node] = result
    return cq.replaced(fn, replacements.get) if replacements else fn


def recover(nodes, pairs=(), entries=()):
    """Return rewritten functions and evidence for every fragmented join."""
    out, rows = [], []
    analyse = cache(_analyse)
    resolve = _pair_sources(nodes, entries, analyse, pairs)
    for fn in nodes:
        if isinstance(fn, c.FuncDef):
            candidates = Counter(n for n in cq.walk(fn.body) if join(n))
            if candidates:
                fn = _recover(fn, candidates, rows, pairs, analyse, resolve)
        out.append(fn)
    return out, rows

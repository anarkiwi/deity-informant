"""Recover paired loads and range-proven byte compositions in evaluation order."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import cache

from pycparser import c_ast as c
from wayward_eagle.c import flow, query as cq, text

from . import cnodes as cn, fixedviews, indexproof, lookaside, returnpairs, wordorigins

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
    lane: fixedviews.Lane | None = None

    @property
    def column(self):
        return self.coord.column_view if isinstance(self.coord, cn.Prov) else None

    def sources(self, high):
        """Identify the relative displacement even across calls and branch joins."""
        if self.name != high.name and self.column and high.column:
            delta = high.column.offset - self.column.offset
            if delta > 0:
                return self.name, f"{high.name}[{delta}]"
            if delta < 0:
                return f"{self.name}[{-delta}]", high.name
        return self.name, high.name

    def matches(self, high, held):
        if self.lane or high.lane:
            return bool(self.lane and high.lane and self.lane.matches(high.lane))
        if self.row != high.row or (self.row and not held):
            return False
        if self.name != high.name:
            if cn.key(self.subscript) == cn.key(high.subscript):
                return True
            a, b = self.column, high.column
            return bool(a and b and a.selector == b.selector and a.parallel(b))
        return (
            held
            and not self.row
            and lookaside._follows((self.name, self.subscript), (high.name, high.subscript))
        )


def _source(expr, own, lanes):
    """An element or row field indexed only by local scalar values."""
    at = _byte(expr)
    if at in lanes:
        lane = lanes[at]
        origin = _Origin(lane.name, lane.index, at.args.exprs[0].coord, lane=lane)
    elif lookaside.element(at):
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


@dataclass(frozen=True)
class _Field:
    name: str
    position: int
    offset: int
    column: cn.Column | None = None


def _field(at, origin, vertex):
    """An array load indexed by a surviving byte argument plus a constant."""
    deps = cq.reads(at.subscript)
    if len(deps) != 1 or at.row or at.lane:
        return None
    index = cn.ident(next(iter(deps)))
    param = origin(index, vertex)
    if isinstance(param, _Parameter) and at.column:
        return _Field(at.name, param.position, at.column.offset, at.column)
    key, offset = lookaside._offset(at.subscript)
    if isinstance(param, _Parameter) and key == cn.key(index) and 0 <= offset <= 65535 - 255:
        return _Field(at.name, param.position, offset)
    return None


def _dependencies(at):
    return cq.reads(at.subscript) if isinstance(at, _Origin) else set()


def _available(cfg, own, parameters, scalars, lanes):
    """Must-reaching byte definitions, killed by writing the byte or its index.

    Copies acquire their source's index dependencies once its definition reaches
    them on every path. The original read may have been overwritten in memory.
    """
    changed = [cq.writes(st) if st is not None else set() for st in cfg.nodes]
    barriers = set()
    if scalars:
        reads = {lookaside.DATA, lookaside.READ, lookaside.NEXT, lookaside.ROW}
        barriers = {
            i
            for i in cfg.order
            if cfg.nodes[i] is not None
            and any(cq.callee(call) not in reads for call in cq.calls(cfg.nodes[i]))
        }
    indexes = own | scalars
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
        elif at := _source(expr, own if i in barriers else indexes, lanes):
            if not changed[i] & cq.reads(at.subscript):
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
        if barriers:
            affected = 0
            for name in scalars & stop.keys():
                affected |= stop[name]
            for i in barriers:
                kill[i] |= affected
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


def _pair_flow(cfg, changed, held, defs, into):
    """Intersect completed pairs by ordered storage sources, independent of selector."""

    @cache
    def available(low, high):
        bits = {}
        gen = [0] * len(cfg.nodes)
        for name, other in ((low, high), (high, low)):
            for i in flow.bits(defs[name]):
                at = held[i]
                if not isinstance(at, _Origin) or other in changed[i]:
                    continue
                before = held.get((into[i] & defs[other]).bit_length() - 1)
                if not isinstance(before, _Origin):
                    continue
                lo, hi = (at, before) if name == low else (before, at)
                if lo.matches(hi, held=True):
                    gen[i] = bits.setdefault(lo.sources(hi), 1 << len(bits))
        if not bits:
            return {}
        universe = (1 << len(bits)) - 1
        kill = [universe if low in writes or high in writes else 0 for writes in changed]
        incoming, _ = flow.solve(cfg, gen, kill, universe=universe)
        sources = {bit: pair for pair, bit in bits.items()}
        return {i: sources[incoming[i]] for i in cfg.order if incoming[i]}

    return available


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


def _local_indices(fn, cfg):
    names, decls = cn.local_decls(fn)
    own = {d.name for d in decls if cn.is_byte(d.type) or cq.spelled(d.type, "uint16_t")}
    return names, indexproof.Indices(cfg, own)


def _analyse(fn, scalars=frozenset(), lanes=None, returned=None, local_indices=_local_indices):
    cfg = flow.build(fn.body)
    names, indices = local_indices(fn, cfg)
    scalars = scalars - names.keys()
    lanes = lanes or {}
    own = indices.own
    held, defs, into, changed = _available(cfg, own, flow.parameters(fn), scalars, lanes)
    available = _pair_flow(cfg, changed, held, defs, into)
    calls = defaultdict(list)
    for i in cfg.order:
        if (st := cfg.nodes[i]) is not None:
            for call in cq.calls(st):
                calls[cq.callee(call)].append((i, cq.arguments(call)))

    def origin(x, vertex):
        if isinstance(x, c.ID):
            return held.get((into[vertex] & defs[x.name]).bit_length() - 1)
        return _source(x, own, lanes)

    def operands(low, high, vertex, pairs):
        x, y = _byte(low), _byte(high)
        lo, hi = origin(x, vertex), origin(y, vertex)
        source = _scalar_pair(x, y, pairs, own)
        if isinstance(x, c.ID) and isinstance(y, c.ID):
            if returned:
                source = returned.get((fn.decl.name, vertex, x.name, y.name), source)
            if not source and (lo is None or hi is None) and x.name != y.name:
                source = available(x.name, y.name).get(vertex)
            if (
                isinstance(lo, _Origin)
                and isinstance(hi, _Origin)
                and lo.name == hi.name
                and not lo.row
                and indices.adjacent(vertex, lo.subscript, hi.subscript)
            ):
                if not changed[vertex] & cq.reads(lo.subscript):
                    source = lo.name, hi.name
        if isinstance(lo, _Origin) and isinstance(hi, _Parameter):
            lo = _field(lo, origin, vertex) or lo
        elif isinstance(hi, _Origin) and isinstance(lo, _Parameter):
            hi = _field(hi, origin, vertex) or hi
        return x, y, lo, hi, source

    return cfg, changed, operands, calls


def _scalar_pair(x, y, pairs, own):
    if isinstance(x, c.ID) and isinstance(y, c.ID):
        pair = x.name, y.name
        if pair in pairs and not own.intersection(pair):
            return pair
    return None


def _mixed(fn, field, other, args, changed, operands, vertex, pairs, reverse):
    """Compare a helper's field with the caller's held byte at the actual index."""
    index, value = args[field.position], args[other]
    if not isinstance(index, c.ID) or not isinstance(value, c.ID):
        return None
    _, decls = cn.local_decls(fn)
    if not any(d.name == index.name and cn.is_byte(d.type) for d in decls):
        return None
    _, _, at, _, _ = operands(value, value, vertex, pairs)
    if (
        not isinstance(at, _Origin)
        or at.row
        or at.lane
        or {index.name, value.name} & changed[vertex]
    ):
        return None
    if field.column and at.column and field.name != at.name and field.offset != at.column.offset:
        if at.column.selector != index.name or not field.column.parallel(at.column):
            return None
        names = at.sources(field)
        return names if reverse else names[::-1]
    names = field.name, at.name
    base, delta = lookaside._offset(at.subscript)
    if base != cn.key(index) or not 0 <= field.offset <= 65535 - 255:
        return None
    if field.name == at.name:
        if delta != field.offset + (-1 if reverse else 1):
            return None
    elif delta != field.offset:
        return None
    return names[::-1] if reverse else names


def _arguments(fn, analysis, callee, a, b, pairs):
    """Origins at each reachable call, keeping the two argument positions correlated."""
    _, changed, operands, calls = analysis
    for i, args in calls[callee]:
        if any((k.position if isinstance(k, _Field) else k) >= len(args) for k in (a, b)):
            yield None
            return
        if isinstance(a, _Field) or isinstance(b, _Field):
            reverse = isinstance(b, _Field)
            field, other = (b, a) if reverse else (a, b)
            yield _mixed(fn, field, other, args, changed, operands, i, pairs, reverse)
            continue
        x, y, lo, hi, scalar = operands(args[a], args[b], i, pairs)
        if changed[i] & (cq.reads(x) | cq.reads(y) | _dependencies(lo) | _dependencies(hi)):
            yield None
        elif scalar:
            yield scalar
        elif isinstance(lo, _Parameter) and isinstance(hi, _Parameter):
            yield lo, hi
        elif isinstance(lo, _Origin) and isinstance(hi, _Origin):
            held = isinstance(x, c.ID) and isinstance(y, c.ID)
            yield lo.sources(hi) if lo.matches(hi, held) else None
        else:
            yield None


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
                for pair in _arguments(fn, analyse(fn), callee, a, b, pairs):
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


def _arithmetic(expr):
    """An operation on the byte value itself, excluding arithmetic in an address."""
    return (isinstance(expr, c.BinaryOp) and expr.op in {"+", "-", "*", "/", "%", "<<", ">>"}) or (
        isinstance(expr, c.UnaryOp) and expr.op == "-"
    )


def _producer(indices, vertex, value):
    """Follow only copies whose defining statement reaches every incoming edge."""
    while isinstance(value, c.ID):
        vertex, value = indices.source(vertex, value.name)
        value = _byte(value)
    return vertex, value


def _upper_of(indices, source, vertex, value):
    """A high byte may be adjusted before the first iteration."""
    while True:
        vertex, value = _producer(indices, vertex, _byte(value))
        if upper := lookaside.shifted(value, ">>"):
            return _producer(indices, vertex, _byte(upper)) == source
        if not isinstance(value, c.BinaryOp) or value.op not in {"+", "-", ">>"}:
            return False
        value = value.left


def _split(indices, left, right):
    """Common arithmetic producer of a low byte and a possibly adjusted high byte."""
    i, lo = _producer(indices, left[0], _byte(left[1]))
    j, hi = _producer(indices, right[0], _byte(right[1]))
    if all(
        isinstance(x, c.BinaryOp) and x.op == "^" and isinstance(x.right, c.Constant)
        for x in (lo, hi)
    ) and cn.key(lo.right) == cn.key(hi.right):
        i, lo = _producer(indices, i, _byte(lo.left))
        j, hi = _producer(indices, j, _byte(hi.left))
    if _arithmetic(lo) and _upper_of(indices, (i, lo), j, hi):
        return i, lo
    return None


def _feedback(indices, changed, vertex, node, low, high):
    """Recognize a join's own update or arithmetic on every route to a later join."""
    cfg = indices.cfg
    todo, seen = list(cfg.pred[vertex]), set()
    complete = True
    update = False
    while todo:
        i = todo.pop()
        if i in seen:
            continue
        seen.add(i)
        if i == cfg.entry:
            complete = False
            continue
        if not changed[i].intersection((low, high)):
            todo.extend(cfg.pred[i])
            continue
        name, value = cn.definition(cfg.nodes[i])
        if name not in (low, high) or value is None:
            complete = False
            continue
        other = high if name == low else low
        j, previous = indices.source(i, other)
        if previous is None or other in changed[i]:
            complete = False
            continue
        left, right = ((i, value), (j, previous)) if name == low else ((j, previous), (i, value))
        if not (split := _split(indices, left, right)):
            complete = False
            continue
        source, op = split
        for _, x in op.children():
            operand = _producer(indices, source, _byte(x))[1]
            if operand is node:
                return True
            if pair := join(operand):
                update |= all(
                    isinstance(_byte(y), c.ID) and _byte(y).name == target
                    for y, target in zip(pair, (low, high))
                )
    return complete and update


def _composition(indices, changed, vertex, node, a, b, same):
    if changed[vertex] & cq.reads(node):
        return "unknown"
    local = isinstance(a, c.ID) and isinstance(b, c.ID) and {a.name, b.name} <= indices.own
    if local and (a.name == b.name or same):
        return "repeated"
    if any(_arithmetic(_producer(indices, vertex, x)[1]) for x in (a, b)):
        return "arithmetic"
    if local and _feedback(indices, changed, vertex, node, a.name, b.name):
        return "arithmetic"
    return "unknown"


def _recover(fn, candidates, rows, pairs, analyse, resolve, local_indices, origins):
    cfg, changed, operands, _ = analyse(fn)
    _, indices = local_indices(fn, cfg)
    replacements = {}
    for i, st in enumerate(cfg.nodes):
        if st is None:
            continue
        for node in cq.walk(st):
            if node not in candidates:
                continue
            low, high = join(node)
            a, b, lo, hi, sources = operands(low, high, i, pairs)
            same = lo is not None and lo is hi
            if isinstance(lo, _Parameter) and isinstance(hi, _Parameter):
                sources = resolve(fn.decl.name, lo.position, hi.position)
            elif isinstance(lo, _Field):
                sources = resolve(fn.decl.name, lo, hi.position)
            elif isinstance(hi, _Field):
                sources = resolve(fn.decl.name, lo.position, hi)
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
            composition = "paired" if recovered else None
            producers = {}
            if computed:
                composition = _composition(indices, changed, i, node, a, b, same)
                if composition == "unknown" and origins is not None:
                    composition, producers = origins.classify(fn, i, low, high)
            index = text(lo.subscript) if not (sources or reason) else None
            if not sources and not reason:
                sources = lo.sources(hi)
            rows.append(
                {
                    "function": fn.decl.name,
                    "recovered": recovered,
                    "reason": "" if recovered else reason,
                    "pair_rejection": reason,
                    **cn.view_identity(node),
                    "low": sources[0] if sources else lo.name if lo else None,
                    "high": sources[1] if sources else hi.name if hi else None,
                    "index": index,
                    "computed": computed,
                    "composition": composition,
                    **({"producers": producers} if producers else {}),
                    "evidence": {"low": _evidence(a, lo), "high": _evidence(b, hi)},
                }
            )
            if recovered:
                if not computed and lo and hi and lo.lane and hi.lane:
                    lo.lane.paired = hi.lane.paired = True
                result = cn.call(JOIN, low, b if cn.cast_type(high) == "uint16_t" else high)
                sources = None if computed else sources
                result.coord = replace(cn.prov(node), word_sources=sources)
                replacements[node] = result
    return cq.replaced(fn, replacements.get) if replacements else fn


def recover(
    nodes, pairs=(), entries=(), *, scalars=(), lanes=None, result_types=None, byte_sources=None
):
    """Return rewritten functions and evidence for every fragmented join."""
    out, rows = [], []
    returned = {}
    stable = set(scalars)
    for fn in nodes:
        if stable and isinstance(fn, c.FuncDef):
            stable.difference_update(cq.addressed(fn.body))

    local_indices = cache(_local_indices)

    @cache
    def analyse(fn):
        return _analyse(fn, stable, lanes, returned, local_indices)

    returned.update(returnpairs.recover(nodes, analyse, result_types))
    resolve = _pair_sources(nodes, entries, analyse, pairs)
    origins = (
        wordorigins.Origins(nodes, entries, analyse, byte_sources, result_types)
        if byte_sources is not None
        else None
    )
    for fn in nodes:
        if isinstance(fn, c.FuncDef):
            candidates = Counter(n for n in cq.walk(fn.body) if join(n))
            if candidates:
                fn = _recover(fn, candidates, rows, pairs, analyse, resolve, local_indices, origins)
        out.append(fn)
    return out, rows

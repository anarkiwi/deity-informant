"""Split byte tables addressed through fixed words within existing storage."""

from dataclasses import dataclass, replace

from pycparser import c_ast as c
from wayward_eagle.c import flow, query

from . import cnodes as cn, indexproof, lookaside, stateviews


@dataclass
class Lane:
    """One byte column and its inclusive address bounds at a read."""

    name: str
    index: c.Node
    base: int
    bounds: tuple
    even: bool
    paired: bool = False
    targets: frozenset = frozenset()

    def matches(self, high):
        """Two disjoint ranges, or even and odd bytes of interleaved entries."""
        if indexproof.key(self.index) != indexproof.key(high.index) or self.base == high.base:
            return False
        return (
            self.bounds[1] < high.bounds[0]
            or high.bounds[1] < self.bounds[0]
            or bool(self.targets and high.targets and self.targets.isdisjoint(high.targets))
            or (self.even and high.even and (self.base - high.base) % 2 == 1)
        )


def _lane(candidate, span, limits, even):
    obj, base, index = candidate
    value, label = base
    lo, hi = limits
    low, high = value + lo, value + hi
    targets = frozenset()
    if evidence := stateviews.origins(obj):
        if any(o.write for o in evidence):
            return None
        if all(o.targets for o in evidence):
            targets = frozenset().union(*(o.targets for o in evidence))
            if min(targets) < low or max(targets) > high:
                return None
            low, high = min(targets), max(targets)
        else:
            low = max(low, min(o.interval[0] for o in evidence))
            high = min(high, max(o.interval[1] for o in evidence))
    if max(value, span[0]) <= low <= high < min(65536, span[1]):
        return Lane(f"{obj.name}[{label}]", index, value, (low, high), even, targets=targets)
    return None


def _candidate(call, constants, spans):
    if query.callee(call) != lookaside.DATA:
        return None
    obj, address = query.arguments(call)
    if not isinstance(obj, c.ID) or obj.name not in spans:
        return None
    if not isinstance(address, c.BinaryOp) or address.op != "+":
        return None
    for base, index in ((address.left, address.right), (address.right, address.left)):
        if (
            isinstance(base, c.ID)
            and isinstance(base.coord, cn.Prov)
            and base.coord.word_kind == "fixed"
            and base.name in constants
            and query.reads(index)
        ):
            return obj, (constants[base.name], base.name), index
    return None


def _inline(node, lanes, aliases, spans):
    if (
        not isinstance(node, c.BinaryOp)
        or node.op != "|"
        or not isinstance(node.coord, cn.Prov)
        or node.coord.word_kind != "computed"
    ):
        return
    for up, low in ((node.left, node.right), (node.right, node.left)):
        if not (high := lookaside.shifted(up, "<<")):
            continue
        high = high.expr if cn.cast_type(high) == "uint16_t" else high
        if low in lanes and high in lanes and lanes[low].matches(lanes[high]):
            lo, hi = lanes[low], lanes[high]
            lo.paired = hi.paired = True
            node.coord = replace(node.coord, word_sources=(lo.name, hi.name))
        elif pair := stateviews.pointer(low, high, aliases, spans):
            node.coord = replace(node.coord, word_sources=pair)


def bind(nodes, constants, spans, aliases=None, scalars=(), roles=None):
    """Identify indexed bytes with bounded, non-overlapping storage at word uses."""
    lanes, candidates = {}, []
    aliases = aliases or {}
    for fn in nodes:
        if not isinstance(fn, c.FuncDef):
            continue
        sites = {x: site for x in query.calls(fn.body) if (site := _candidate(x, constants, spans))}
        if sites:
            candidates.extend(sites.values())
            names, decls = cn.local_decls(fn)
            own = {d.name for d in decls if cn.is_byte(d.type)}
            globals_ = set(scalars) - names.keys() - query.addressed(fn.body)
            cfg = flow.build(fn.body)
            indices = indexproof.Indices(cfg, own)
            for i in cfg.order:
                if (st := cfg.nodes[i]) is None:
                    continue
                for call in query.calls(st):
                    if call not in sites:
                        continue
                    obj, _, index = sites[call]
                    limits = indices.bounds(i, index)
                    if isinstance(index, c.ID) and index.name in globals_:
                        limits = (0, 255)
                    if limits and (
                        lane := _lane(sites[call], spans[obj.name], limits, indices.even(i, index))
                    ):
                        lanes[call] = lane
        for node in query.walk(fn.body):
            if (
                roles
                and isinstance(node, c.BinaryOp)
                and (sources := stateviews.positioned(node, roles))
            ):
                node.coord = replace(cn.prov(node), word_sources=sources)
            else:
                _inline(node, lanes, aliases, spans)
    return lanes, stateviews.arrays(candidates, aliases, spans)

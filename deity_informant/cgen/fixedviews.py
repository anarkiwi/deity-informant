"""Split byte tables addressed through fixed words within existing storage."""

from dataclasses import dataclass

from pycparser import c_ast as c
from wayward_eagle.c import flow, query

from . import cnodes as cn, indexproof, lookaside


@dataclass
class Lane:
    """One byte column and its inclusive address bounds at a read."""

    name: str
    index: c.ID
    base: int
    bounds: tuple
    even: bool
    paired: bool = False

    def matches(self, high):
        """Two disjoint ranges, or even and odd bytes of interleaved entries."""
        if self.index.name != high.index.name or self.base == high.base:
            return False
        return (
            self.bounds[1] < high.bounds[0]
            or high.bounds[1] < self.bounds[0]
            or (self.even and high.even and (self.base - high.base) % 2 == 1)
        )


def _bounds(obj, base, span):
    """Intersect the byte index range with every certified access to the object."""
    coord = obj.coord
    low, high = base, base + 255
    if isinstance(coord, cn.Prov) and coord.origin:
        origins = (coord.origin, *coord.companions)
        if any(o.write for o in origins):
            return None
        low = min(min(o.targets) if o.targets else o.interval[0] for o in origins)
        high = max(max(o.targets) if o.targets else o.interval[1] for o in origins)
    if base <= low <= high <= min(65535, base + 255) and span[0] <= low and high < span[1]:
        return low, high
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
            and isinstance(index, c.ID)
            and isinstance(base.coord, cn.Prov)
            and base.coord.word_kind == "fixed"
            and base.name in constants
        ):
            value = constants[base.name]
            if bounds := _bounds(obj, value, spans[obj.name]):
                return Lane(f"{obj.name}[{base.name}]", index, value, bounds, False)
    return None


def _inline(node, lanes):
    if (
        not isinstance(node, c.BinaryOp)
        or node.op != "|"
        or not isinstance(node.coord, cn.Prov)
        or node.coord.word_kind != "computed"
    ):
        return
    for up, low in ((node.left, node.right), (node.right, node.left)):
        if low not in lanes or not (high := lookaside.shifted(up, "<<")):
            continue
        high = high.expr if cn.cast_type(high) == "uint16_t" else high
        if high in lanes and lanes[low].matches(lanes[high]):
            lo, hi = lanes[low], lanes[high]
            lo.paired = hi.paired = True
            node.coord.word_sources = lo.name, hi.name


def bind(nodes, constants, spans):
    """Identify indexed bytes with bounded, non-overlapping storage at word uses."""
    lanes = {}
    for fn in nodes:
        if not isinstance(fn, c.FuncDef):
            continue
        candidates = {
            x: lane for x in query.calls(fn.body) if (lane := _candidate(x, constants, spans))
        }
        if not candidates:
            continue
        _, decls = cn.local_decls(fn)
        own = {d.name for d in decls if cn.is_byte(d.type)}
        cfg = flow.build(fn.body)
        indices = indexproof.Indices(cfg, own)
        for i in cfg.order:
            if (st := cfg.nodes[i]) is None:
                continue
            for call in query.calls(st):
                if (lane := candidates.get(call)) and lane.index.name in own:
                    lane.even = bool(indices.zero_bits(i, lane.index.name) & 1)
                    lanes[call] = lane
        for node in query.walk(fn.body):
            _inline(node, lanes)
    return lanes

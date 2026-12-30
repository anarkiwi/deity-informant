"""Certified logical storage over the initialized MLIR allocations."""

from collections import defaultdict

from cloudchaymber.isa import is_rmw

from . import addressviews, arithmetic, bus, stateviews, header
from .placement import Placement


def _constant(f, v):
    if pair := arithmetic.joined_bytes(f, v):
        upper, lower = (f.defining(x, "memref.load") for x in pair)
        if (
            upper
            and lower
            and f.symbols not in (upper.args[0], lower.args[0])
            and f.iv(f.address(upper))[0] == f.iv(f.address(lower))[0] + 1
        ):
            high, low = f.named(upper), f.named(lower)
            if high is not None and low is not None:
                return int(high) << 8 | int(low)
    return None


def _displaced(f, args):
    for v in args:
        base, offset = f.split(v)
        if offset is not None and (ext := f.defining(offset, "arith.extui")):
            offset = ext.args[0]
        if offset in f.ktabs:
            return base, tuple(map(int, f.ktabs[offset]))
    return None


def displaced_rows(mod, name, span, evidence, displacement):
    """Recover the occupied indices of each proven instance displacement."""
    base, offsets = displacement
    known = addressviews.rows_of(mod, evidence, offsets)
    if not known or known[0] != base:
        return None
    start, stop = min(evidence.targets), max(evidence.targets) + 1
    if not 0 <= base <= start or not span[0] <= start < stop <= min(span[1], 65536):
        return None
    view = stateviews.footprint(name, span[0], start, stop, evidence.targets, start)
    view.update(
        kind="object",
        name=f"{name}_rows_{base:04x}",
        base=base,
        rows=[{"offset": d, "indices": ix} for d, ix in sorted(known[1].items())],
    )
    return view


def _update(access, pcs):
    return bool(pcs) and all(
        pc is not None and all(is_rmw(op) for op in access.forms.get(pc, (access.image[pc],)))
        for pc in pcs
    )


def plan(mod):
    """Match immutable bases and stream objects to certified bus targets."""
    if mod.proof is None:
        return {}
    displaced = {}
    by_base = defaultdict(list)
    updates = defaultdict(list)
    streams = defaultdict(list)
    spans = {k: (a, a + n) for k, (a, n) in header._arrays(mod.mem).items()}
    origins = {}
    for f in mod.funcs:
        placement = Placement(mod, f)
        for op, iv, per in f.accesses():
            if op.view_id is None or id(op) in f.dropped or op.name == "func.call":
                continue
            address = f.defining(f.address(op), "arith.addi")
            if not address or f.types[address.res[0]] != "i16":
                continue
            how = placement.decide(op, iv, per)
            if how[0] == "barray":
                b = how[1]
                if (j := mod.object_of(b, f, op)) is not None:
                    streams[f"O{b}_{j}"].append(op.view_id)
                continue
            if how[0] not in ("region", "held"):
                continue
            name = header._array(how if how[0] == "held" else how[1])
            lo, hi = spans[name]
            pcs = mod.copies_of(f.name, op.pc)
            evidence = bus.origin(f, op, pcs, f.addr_iv(op), (lo, hi - lo))
            displacement = _displaced(f, address.args)
            if displacement and (
                row := displaced_rows(mod, name, spans[name], evidence, displacement)
            ):
                displaced[op.view_id] = row
                continue
            bases = [base for v in address.args if (base := _constant(f, v)) is not None]
            if len(bases) == 1:
                group = updates if _update(mod.access, pcs) else by_base
                group[name, bases[0]].append(op.view_id)
                origins[op.view_id] = (evidence,)
    excluded = {a for (_, write), targets in mod.proof.accesses.items() if write for a in targets}
    excluded.update(mod.mem.vol.nonzero()[0])
    plans = stateviews.storage_views(by_base, spans, excluded, mod, origins.__getitem__)
    plans.update(stateviews.storage_views(updates, spans, excluded, mod, origins.__getitem__))
    for name, (_, _, descriptor) in addressviews.streams_of(mod, streams):
        plans.update(dict.fromkeys(streams[name], descriptor))
    return plans | displaced

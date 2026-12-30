"""Prove indexed reads name an emitted stream or a unique data object."""

from pycparser import c_ast as c
from wayward_eagle.c import query

from . import cnodes as cn, header, lookaside, stateviews


def _targets(mod, pcs, *, stores=False):
    """Certified data slots for every instruction represented by a view."""
    targets = set()
    for pc in pcs:
        if pc is None:
            return set()
        seen = set(mod.own_accesses(pc, False))
        if stores:
            seen.update(mod.own_accesses(pc, True))
        if not seen:
            return set()
        targets.update(map(int, seen))
    return targets


def _descriptor(name, region, start, base, stop, targets):
    storage = stateviews.footprint(region, start, base, stop, targets, base)
    storage.update(kind="object", name=name)
    return storage


def streams_of(mod, names):
    """Block readers carry their registered stream identifier instead of an origin."""
    for b, (extents, _) in mod.block_objs.items():
        start, end = mod.mem.blocks[b]
        for j, (base, stop) in enumerate(extents):
            name = f"O{b}_{j}"
            if name not in names or (b, j) in mod.bindings or not start <= base < stop <= end:
                continue
            pcs = mod.object_sites(b, j)
            targets = _targets(mod, pcs)
            if targets and min(targets) == base and max(targets) + 1 == stop:
                yield name, (pcs, targets, _descriptor(name, f"B{b}", start, base, stop, targets))


def _objects(mod, regions):
    """Map certified offsets to a single owner, leaving overlaps ambiguous."""
    spans = header._arrays(mod.mem)
    owners, descriptors = {}, {}
    for base, (name, place, pcs) in mod.dobjs.items():
        region = header._array(place)
        if region not in regions:
            continue
        start, size = spans[region]
        targets = _targets(mod, pcs, stores=True)
        if not targets or not start <= base <= min(targets) <= max(targets) < start + size:
            continue
        stop = max(targets) + 1
        if stop > base + mod.ext_len.get(base, stop - base):
            continue
        descriptors[name] = _descriptor(name, region, start, base, stop, targets)
        for address in targets:
            key = region, address
            if owners.setdefault(key, name) != name:
                owners[key] = None
    return owners, descriptors


def _reads(nodes):
    for fn in nodes:
        if not isinstance(fn, c.FuncDef):
            continue
        declared = None
        for call in query.calls(fn.body):
            if query.callee(call) != lookaside.DATA:
                continue
            obj, address = query.arguments(call)
            if isinstance(obj, c.ID) and isinstance(address, c.BinaryOp) and address.op == "+":
                if declared is None:
                    declared = {d.name for d in query.walk(fn) if isinstance(d, c.Decl)}
                if obj.name not in declared:
                    yield obj, address


def _evidence(mod, obj, pcs):
    at = obj.coord
    if isinstance(at, cn.Prov):
        reads, write = at.access
        if write or at.also or (pcs is not None and not set(reads) <= pcs):
            return None
    targets = set()
    for site in stateviews.origins(obj):
        if site.write or site.slot != "data" or not site.targets:
            return None
        if pcs is not None and not set(site.pcs) <= pcs:
            return None
        if site.targets != _targets(mod, site.pcs):
            return None
        targets.update(site.targets)
    return targets


def rows_of(mod, site, offsets):
    """Match each instruction copy to its own displacement and data-slot indices."""
    if site.slot != "data" or len(site.pcs) != len(offsets) or not site.targets:
        return None
    slots = mod.access.last_slots(mod.proof)
    base, rows, targets = None, {}, set()
    for pc, delta in zip(site.pcs, offsets):
        if pc == 0 and not mod.proof.ran(pc):
            continue
        key = pc, site.write
        pairs = (mod.proof.bases or {}).get((*key, slots.get(key, -1)))
        if not pairs or delta in rows:
            return None
        if base is None:
            base = int(next(iter(pairs))[0]) - delta
        if any(b != base + delta or not 0 <= i <= 255 for b, i in pairs):
            return None
        seen = {int(b) + int(i) for b, i in pairs}
        if not targets.isdisjoint(seen) or seen != set(mod.own_accesses(*key)):
            return None
        rows[delta] = sorted(int(i) for _, i in pairs)
        targets.update(seen)
    if len(rows) > 1 and targets == site.targets:
        return base, rows
    return None


def _displaced(mod, obj, address, region, tables, spans):
    """A relocated array whose row offsets are a constant table of instance values."""
    origins = stateviews.origins(obj)
    expr = address.left
    if len(origins) != 1 or region not in spans or not isinstance(address.right, c.ID):
        return None
    if not isinstance(expr, c.BinaryOp) or expr.op != "+" or not lookaside.element(expr.right):
        return None
    anchor, table = expr.left, expr.right.name.name
    if not isinstance(anchor.coord, cn.Prov) or anchor.coord.word_kind != "relocated":
        return None
    site = origins[0]
    known = rows_of(mod, site, tables.get(table, ()))
    if not known:
        return None
    base, rows = known
    start, size = spans[region]
    first, stop = min(site.targets), max(site.targets) + 1
    if not 0 <= base <= first or not start <= first < stop <= min(start + size, 65536):
        return None
    symbol, offset = mod.mem.base(base)
    if not symbol or lookaside._offset(anchor) != (cn.key(cn.ident(symbol)), offset):
        return None
    name = f"{region}[{symbol}+{offset}+{table}]"
    storage = _descriptor(name, region, start, first, stop, site.targets)
    storage["rows"] = [{"offset": d, "indices": ix} for d, ix in sorted(rows.items())]
    storage["base"] = base
    return storage


def bind(nodes, mod):
    """Bind address expressions to certified storage without inferring a table role."""
    if mod.proof is None:
        return {}
    reads = {}
    for obj, address in _reads(nodes):
        alias = mod.access_aliases.get(obj.name)
        if alias and (not alias.get("absolute") or alias.get("offset")):
            continue
        reads[obj] = stateviews.region(obj, mod.access_aliases), address
    if not reads:
        return {}
    regions = {r for r, _ in reads.values()}
    streams = dict(streams_of(mod, regions))
    owners, descriptors = _objects(mod, regions)
    result = {}
    tables = {name: values for (width, values), name in mod.tables.items() if width in (8, 16)}
    spans = header._arrays(mod.mem)
    for obj, (region, address) in reads.items():
        if obj.name == region and region in streams:
            pcs, seen, storage = streams[region]
            targets = _evidence(mod, obj, pcs)
            if targets is not None and targets <= seen:
                result[obj] = storage
        elif storage := _displaced(mod, obj, address, region, tables, spans):
            result[obj] = storage
        elif targets := _evidence(mod, obj, None):
            matches = {owners.get((region, a)) for a in targets}
            if len(matches) == 1 and None not in matches:
                result[obj] = descriptors[matches.pop()]
    return result

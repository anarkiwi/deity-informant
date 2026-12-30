"""Logical byte-indexed views of the physical MLIR allocations."""

from bisect import bisect_right
from collections import defaultdict

from deity_informant_6502.isa import is_rmw
from networkx.utils import UnionFind


def _targets(mod, fn, op, row):
    """Require the complete data footprint of every instruction copy."""
    pcs = row["pcs"]
    if not pcs or None in pcs:
        return set(), False
    copies = [mod.own_accesses(pc, row["write"]) for pc in pcs]
    targets = set(mod.certified(fn, op) or ())
    edges = [edge for run in mod.backing_intervals[op] for edge in run]
    complete = all(copies) and targets == set().union(*copies)
    return targets, complete and all(bisect_right(edges, a) % 2 for a in targets)


def _groups(mod, rows, operations):
    groups = defaultdict(list)
    for row in rows:
        storage = row.get("storage", {})
        if (
            row.get("kind") != "fixed"
            or "base" not in storage
            or storage["kind"] in ("cell", "object")
        ):
            continue
        fn, op = operations[row["view_id"]]
        update = bool(row["pcs"]) and all(
            pc is not None
            and all(is_rmw(code) for code in mod.access.forms.get(pc, (mod.access.image[pc],)))
            for pc in row["pcs"]
        )
        groups[storage["region"], update, storage["base"]].append((fn, op, row))
    return groups


def _footprint(obj, base, targets):
    """Keep physical rank and logical index coordinates separate."""
    start, stop = min(targets), max(targets) + 1
    if start < max(obj.low, base) or stop > min(obj.high + 1, base + 256):
        return None
    rank = obj.lane.rank(start, obj.low) if obj.lane else start - obj.low
    view = {"offset": rank, "length": stop - start, "first_index": start - base}
    if stop - start != len(targets):
        view["indices"] = sorted(a - base for a in targets)
    return view


def refine(mod, rows, operations):
    """Join intersecting bases using certified addresses, never the padded hull."""
    if mod.proof is None:
        return
    groups = _groups(mod, rows, operations)
    if not groups:
        return
    components = UnionFind(groups)
    owners, views = {}, {}
    written = {a for (_, write), targets in mod.proof.accesses.items() if write for a in targets}
    for key, uses in groups.items():
        name, update, base = key
        obj = mod.storage[uses[0][1]]
        parts = [_targets(mod, fn, op, row) for fn, op, row in uses]
        targets = set().union(*(part for part, _ in parts))
        for a in targets:
            other = owners.setdefault((name, update, a), key)
            if other != key:
                components.union(key, other)
        if not all(ok for _, ok in parts) or any(mod.mem.vol[a] for a in targets):
            continue
        view = _footprint(obj, base, targets)
        if not view:
            continue
        modes = {row["write"] for _, _, row in uses}
        if modes == {True}:
            view["kind"] = "store"
        elif modes == {True, False}:
            view["kind"] = "state"
        elif targets.isdisjoint(written):
            view["kind"] = "cell" if len(targets) == 1 else "lookup"
        views[key] = view
    for keys in components.to_sets():
        if not keys <= views.keys():
            continue
        if len(keys) > 1:
            obj = mod.storage[groups[next(iter(keys))][0][1]]
            offset = min(views[k]["offset"] for k in keys)
            bases = sorted(base - obj.low for _, _, base in keys)
            for key in keys:
                views[key].update(kind="shared", shared_offset=offset, base_offsets=bases)
        for key in keys:
            for _, _, row in groups[key]:
                storage = row["storage"]
                storage.pop("indices", None)
                storage.update(views[key])

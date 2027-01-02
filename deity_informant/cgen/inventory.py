"""Optional storage and semantic evidence for the compiled standalone module."""

from contextlib import contextmanager
from contextvars import ContextVar

import numpy as np
from llvm_irbridge.ir import type_list

from . import (
    arithmetic,
    portable_arrays,
    portable_cursors,
    portable_inventory,
    portable_origins,
    portable_storage,
)
from .func import is_write

enabled = ContextVar("storage_inventory", default=False)


@contextmanager
def collect():
    """Include storage and recovery decisions within this translation context."""
    token = enabled.set(True)
    try:
        yield
    finally:
        enabled.reset(token)


def _table(fn, op, obj, row, words, runs=()):
    if not obj or obj.name != row["object"]:
        row.update(recovered=False, reason="missing_storage")
        return
    base = fn.byte_index(op)
    address = fn.address(op)
    direct = fn.const_of(address)
    kind = "state" if obj.writable else "lookup"
    if obj.size == 1 or direct is not None:
        kind = "cell"
    elif obj.origins:
        kind = "object"
    elif row["write"] and not base:
        kind = "store"
    storage = {"region": obj.name, "offset": 0, "kind": kind}
    if direct is not None and obj.size > 1:
        direct &= 0xFFFF
        storage["offset"] = obj.lane.rank(direct, obj.low) if obj.lane else direct - obj.low
    elif base:
        storage["base"] = base[0]
        if kind not in ("cell", "object"):
            storage["selector"] = base[1]
        if obj.low <= base[0] <= obj.high and not (obj.lane or obj.origins):
            storage["offset"] = base[0] - obj.low
    if obj.lane:
        if obj.lane.points:
            storage["addresses"] = obj.lane.points
        else:
            storage["stride"] = obj.lane.step
    elif (reached := portable_storage.lane(runs)) and reached.step:
        storage["stride"] = reached.step
    row.update(storage=storage, kind="fixed" if base or direct is not None else "computed")
    pending, seen, bases = [address], set(), {}
    while pending:
        value = pending.pop()
        if value in seen:
            continue
        seen.add(value)
        if addition := fn.defining(value, "arith.addi"):
            pending.extend(addition.args)
        elif join := fn.defining(value, "arith.ori"):
            word = words.get(join.view_id)
            if word and word["recovered"] and word["sources"]:
                bases[join.view_id] = word["sources"]
    if bases:
        row.update(
            kind="table",
            word_views=list(bases),
            table=[src for group in bases.values() for src in group],
        )


def _logical_pair(fn, op, tables, locations):
    """Prove the common selector before each array is reduced to physical ranks."""
    high, low = arithmetic.joined_bytes(fn, op.res[0])
    sources = []
    for value in (low, high):
        read = fn.defining(value, "memref.load")
        if (
            not read
            or read.view_id not in tables
            or tables[read.view_id].get("kind") == "folded"
            or f'"tables:{read.view_id}"' not in locations
        ):
            return []
        address = fn.address(read)
        sources.append((read.view_id, address))
    left, lo = sources[0]
    right, hi = sources[1]
    a, x = fn.split(lo)
    b, y = fn.split(hi)
    if x is not None and x == y and a != b:
        selector = x
    elif fn.kparam is not None:
        lower, upper = fn.kvec(lo), fn.kvec(hi)
        if lower is None or upper is None or (lower == upper).any():
            return []
        if np.ptp(lower) == 0 or np.ptp(upper) == 0:
            return []
        selector = fn.kparam
    else:
        return []
    return [
        {
            "function": fn.name,
            "selector": selector,
            "low": low,
            "high": high,
            "views": [left, right],
        }
    ]


def _semantic(mod, origins, locations):
    evidence = origins.report()
    decisions = {"words": [], "tables": []}
    operations = {
        op.view_id: (f, op) for f in mod.funcs for op in f.walk() if hasattr(op, "view_id")
    }
    for kind, rows in evidence.items():
        for identity, row in rows.items():
            fn, op = operations[identity]
            covered = f'"{kind}:{identity}"' in locations
            row.update(
                function=fn.name,
                view_id=identity,
                pcs=mod.copies_of(fn.name, op.pc),
                recovered=covered,
                reason="" if covered else "missing_output",
            )
            if kind == "words":
                if not row["sources"]:
                    row["sources"] = _logical_pair(fn, op, evidence["tables"], locations)
                row["computed"] = not row["sources"]
                if not row["computed"]:
                    row["composition"] = "paired"
            elif row.get("kind") == "folded":
                obj = mod.storage.get(op)
                if op.name != "memref.load" or not obj or obj.writable:
                    raise ValueError(f"expected immutable table read at view {identity}")
                row["object"] = obj.name
                decisions.setdefault("folded_table_reads", []).append(row)
                continue
            else:
                runs = mod.backing_intervals.get(op, ())
                _table(fn, op, mod.storage.get(op), row, evidence["words"], runs)
            decisions[kind].append(row)
    portable_arrays.refine(mod, decisions["tables"], operations)
    return decisions


def _locations(source_maps):
    """Collect view tags from distinct emitted locations, including fused origins."""
    pending = {loc for unit in source_maps.values() for group in unit.values() for loc in group}
    tags = set()
    while pending:
        loc = pending.pop()
        if loc.startswith("fused[") and loc.endswith("]"):
            pending.update(type_list(loc[6:-1]))
        else:
            tags.add(loc.partition("(")[0])
    return tags


def report(mod, program, info, modules, sites):
    """Join physical storage and MLIR decisions to the emitted C locations."""
    result = portable_inventory.report(mod, program, info, sites=sites)
    if program.proof is not None:
        result["address_projection"] = _projection(
            mod.access, program.proof, program.addr_sets or {}
        )
    locations = _locations(info["source_maps"])
    origins = portable_origins.Origins(modules[0]["module"])
    decisions = _semantic(mod, origins, locations)
    decisions.update(portable_cursors.report(mod, origins, locations, modules=modules))
    info["provenance"]["semantic"] = decisions
    result.update(semantic=decisions, smc=dict(info["state"]["smc_operands"]))
    signatures = set(result["signatures"])
    signatures.update(
        "operand/" + key for key, value in result["smc"].items() if key != "bytes" and value
    )
    signatures.update(
        f"semantic/{kind}/" + ("recovered" if row["recovered"] else row["reason"])
        for kind, rows in decisions.items()
        for row in rows
    )
    result["signatures"] = sorted(signatures)
    return result


def unmirrored(storage, intervals, scalar_accesses=None):
    """Stores reaching an address served by more than one independent object.

    Index actual memory operations so padding in overlapping hulls stays inert.
    """
    owner = np.zeros(65536, dtype=np.int32)
    ids = {}
    writes = []

    def accesses():
        for op, runs in intervals.items():
            yield op, storage[op].name, runs
        for op, scalars in (scalar_accesses or {}).items():
            for scalar in scalars:
                yield op, scalar.name, [(scalar.low, scalar.high + 1)]

    for op, name, runs in accesses():
        key = ids.setdefault(name, len(ids) + 1)
        if is_write(op):
            writes.append((op.pc, runs))
        for low, stop in runs:
            view = owner[low:stop]
            view[view == 0] = key
            view[view != key] = -1
    if not (owner < 0).any():
        return []
    return sorted(
        {pc for pc, runs in writes if any((owner[a:b] < 0).any() for a, b in runs)},
        key=lambda v: -1 if v is None else v,
    )


def _projection(access, proof, projected):
    """Compare exported half-open data runs to certified targets at matching PCs."""
    totals = {
        "address_sites": 0,
        "projected_sites": 0,
        "exact_address_sites": 0,
        "projected_targets": 0,
        "certified_targets_compared": 0,
        "excess_targets": 0,
        "omitted_targets": 0,
    }
    for key in proof.accesses:
        targets = access.data(proof, *key)
        if not targets:
            continue
        totals["address_sites"] += 1
        if not (runs := projected.get(key)):
            continue
        totals["projected_sites"] += 1
        size = sum(hi - lo for lo, hi in runs)
        addresses = np.fromiter(targets, dtype=np.int64)
        starts, ends = np.asarray(runs).T
        hits = int(
            np.count_nonzero(
                np.searchsorted(starts, addresses, side="right")
                > np.searchsorted(ends, addresses, side="right")
            )
        )
        totals["exact_address_sites"] += hits == size == len(targets)
        totals["projected_targets"] += size
        totals["certified_targets_compared"] += len(targets)
        totals["excess_targets"] += size - hits
        totals["omitted_targets"] += len(targets) - hits
    return totals

"""Bind indexed accesses to the same packed array in every start state."""

from collections import defaultdict

import numpy as np

from .func import Unknown, is_write


def _bases(mod, f, op, written):
    """Evaluate the SSA base on all initial memories, admitting only invariant loads."""
    pair = f.base_index(op)
    if pair is None:
        return None
    base, _ = pair
    env = {}
    for load in f.loads_in(base):
        addr = f.const_of(f.address(load))
        if (
            addr not in (op.pc + 1, op.pc + 2)
            or addr in written
            or mod.mem.vol[addr]
            or not f.physical_load(load)
            or f.width(load.res[0]) != 8
        ):
            return None
        env[load.res[0]] = mod.starts[:, addr].astype(np.int64)
    if not env:
        return None
    try:
        values = f.evaluate(base, env, {})
    except Unknown:
        return None
    return tuple(map(int, values))


def _candidate(mod, site, written, block, row):
    f, op = site
    if len(mod.copies_of(f.name, op.pc)) != 1:
        row["reason"] = "copies"
        return None
    bases = _bases(mod, f, op, written)
    if not bases or len(set(bases)) == 1:
        row["reason"] = "unstable_or_fixed_base"
        return None
    row["bases"] = bases
    key = op.pc, is_write(op)
    pairs = (mod.proof.bases or {}).get((*key, 0), ())
    lo, end = block
    extent = mod.extents.extent(*key) if mod.extents else None
    offsets = set()
    for base, state in zip(bases, mod.proof.states, strict=True):
        at = state.get(key)
        if not at:
            row["reason"] = "missing_state"
            return None
        if extent and not extent[0] <= base <= max(at) < extent[1]:
            row["reason"] = "overrun"
            return None
        if not lo <= base <= min(at) <= max(at) < end or any(
            (base, a - base) not in pairs or a - base > 255 for a in at
        ):
            row["reason"] = "outside_extent"
            return None
        offsets.update(a - base for a in at)
    return bases, offsets


def plan(mod, block, sites):
    """Group bases with identical relocation deltas and contiguous proven offsets."""
    proof = mod.proof
    if mod.placing or not proof or len(mod.starts) < 2 or len(proof.states) != len(mod.starts):
        return {}
    written = {a for (_, write), at in mod.path_accesses.items() if write for a in at}
    groups = defaultdict(list)
    for f, op in sites:
        if op.pc is None or not mod.modes(op.pc) in ({"absx"}, {"absy"}):
            continue
        row = {"function": f.name, "pc": op.pc, "store": is_write(op), "recovered": False}
        mod.relocations.append(row)
        found = _candidate(mod, (f, op), written, block, row)
        if found:
            bases, offsets = found
            groups[tuple(b - bases[0] for b in bases)].append((id(op), row, offsets))
    result = {}
    for group in groups.values():
        bases = min(row["bases"] for _, row, _ in group)
        covered = {row["bases"][0] - bases[0] + i for _, row, offsets in group for i in offsets}
        starts = sorted(set(bases))
        complete = all(
            any(base in state[row["pc"], row["store"]] for _, row, _ in group)
            for base, state in zip(bases, proof.states, strict=True)
        )
        disjoint = all(a + len(covered) <= b for a, b in zip(starts, starts[1:]))
        for key, row, _ in group:
            if not complete or not disjoint or len(covered) != max(covered) + 1:
                row["reason"] = "ambiguous_extent"
                continue
            delta = row["bases"][0] - bases[0]
            row.update(recovered=True, displacement=delta)
            result[key] = bases, delta
    return result

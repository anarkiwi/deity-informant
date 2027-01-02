"""Where each byte of the emitted storage is in the program's memory, for the layout check."""

import numpy as np
from deity_informant_6502.isa import OPCODES
from deity_informant_analysis import masks

from . import mlir

#: The structure the compiler groups writable storage into.
STATE = "mlir_state"


def elements(obj, state, padding=()):
    """The address each element of a storage object holds in start state ``state``, -1 where
    it holds zero padding, as the object's declaration initializes it."""
    if obj.lane and obj.lane.points:
        at = np.array(obj.lane.points, np.int64)
    else:
        low, high = obj.origins[state] if obj.origins else (obj.low, obj.high)
        at = np.arange(low, high + 1, obj.lane.step if obj.lane else 1, dtype=np.int64)
    out = np.full(obj.size, -1, np.int64)
    out[: len(at)] = at
    for first, last in padding:
        out[(out >= first) & (out <= last)] = -1
    return out


def runs(at):
    """``[(element, address, count, stride)]`` covering the elements of :func:`elements`, and
    ``[(element, count)]`` of its padding."""
    held, out = at >= 0, []
    for first, count in masks.runs(held):
        part = at[first : first + count]
        step = np.diff(part)
        cuts = np.flatnonzero(np.diff(step)) + 1
        for k, (low, high) in enumerate(zip([0, *cuts], [*cuts, len(step)])):
            begin = low + (k > 0)
            n = high - begin + 1
            if n > 1 > step[low]:
                out.extend((first + i, int(part[i]), 1, 1) for i in range(begin, begin + n))
            elif n > 0:
                out.append((first + begin, int(part[begin]), n, int(step[low]) if n > 1 else 1))
    return out, masks.runs(~held)


def vectors(image, starts):
    """The bytes the indirect jumps at ``starts`` read their targets from."""
    at = np.array([pc for pc in starts if OPCODES[image[pc]] == ("JMP", "ind")], np.int64)
    low = np.frombuffer(bytes(image), np.uint8).astype(np.int64)
    low = low[(at + 1) & 0xFFFF] | low[(at + 2) & 0xFFFF] << 8
    return np.concatenate((low, low & 0xFF00 | (low + 1) & 0xFF))


def table(mod, states, modules, code, proof, jumps=()):
    """What the layout check needs of a translation, JSON-ready: per state label the rows
    ``[expr, element, address, count, stride]`` and padding ``[expr, element, count]`` of the
    storage its module keeps, the constants the lift derived, and runs of instruction bytes and
    of the bytes its facts read, with the vectors ``jumps``, and write."""
    objects = [*dict.fromkeys(mod.storage.values()), *mod.carried]
    rows, filler, derived = {}, {}, set()
    for state, (label, item) in enumerate(zip(states, modules, strict=True)):
        declared = {
            mlir.parse(line).prop("sym_name")
            for line in map(str.lstrip, item["module"].splitlines())
            if line.startswith('"memref.global"(')
        }
        derived |= declared.difference(obj.name for obj in objects)
        rows[label], filler[label] = [], []
        for obj in objects:
            if obj.name not in declared:
                continue
            expr = f"{STATE}.{obj.name}" if obj.name in mod.group_state else obj.name
            held, padded = runs(elements(obj, state, mod.padding.get(obj.name, ())))
            rows[label].extend([expr, *row] for row in held)
            filler[label].extend([expr, *row] for row in padded)
    accesses = None
    if proof is not None:
        accesses = {}
        for store, name in ((False, "read"), (True, "written")):
            at = [a for (_, s), taken in proof.accesses.items() if s == store for a in taken]
            at.extend(() if store else jumps)
            accesses[name] = masks.runs(masks.mask(at=at, size=65536))
    return {
        "rows": rows,
        "filler": filler,
        "derived": sorted(derived),
        "code": masks.runs(code),
        "accesses": accesses,
    }

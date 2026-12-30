"""Associate SSA memory operations with certified bus slots."""

from . import cnodes as cn, playloop
from .func import is_write


def bus_slots(mod, pc, write):
    """Separate the pointer bytes of indirect reads and writes from the data bus slot."""
    if write or not mod.modes(pc) <= {"indx", "indy"}:
        yield "data", mod.own_accesses(pc, write)
        return
    key = (pc, False)
    rest = set(mod.proof.accesses.get(key, ()))
    last = mod.access.last_slots(mod.proof).get(key, -1)
    for i in range(last + 1):
        at = mod.proof.slots.get((*key, i), ())
        if i < 2:
            yield ("pointer_low", "pointer_high")[i], at
        elif i == last:
            yield "data", at
        else:
            yield "unknown", at
        rest.difference_update(at)
    if rest:
        yield "unknown", rest


def origin(f, op, pcs, interval, region=None):
    """Meet each instruction copy's bus slots with its SSA address interval."""
    mod, write = f.mod, is_write(op)
    slots = set()
    targets = set()
    for pc, (lo, hi) in mod.copy_ivs(f, op):
        matches = {}
        disjoint = set()
        for name, addresses in bus_slots(mod, pc, write):
            seen = {a for a in addresses if lo <= a <= hi}
            if region is not None:
                start, size = region
                if not any(start <= a < start + size for a in seen):
                    disjoint.update(seen)
                    continue
            if seen:
                matches.setdefault(name, set()).update(seen)
        if matches:
            slots.update(matches)
            targets.update(*matches.values())
        elif disjoint:
            slots.add("unknown")
            targets.update(disjoint)
    slot = slots.pop() if len(slots) == 1 else "unknown"
    role = "pointer" if slot in ("pointer_low", "pointer_high") else playloop.operation_role(f, op)
    return cn.Origin(tuple(pcs), write, interval, frozenset(targets), role, slot)

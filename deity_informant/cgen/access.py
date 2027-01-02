"""Instruction-level memory facts shared by scratch, optimization and emission."""

from collections import defaultdict

from deity_informant_6502.call_layout import BYTE_MAX
from deity_informant_6502.isa import addressing, bus_roles, length, mnemonic, pointer_pair

from .regions import union


class AccessFacts:
    """Keep instruction forms and certified access slots distinct from SSA values.

    Slots describe the bus accesses of one instruction. The address used as
    data by an indirect operation can overlap either byte of its pointer.
    """

    def __init__(self, image, forms=None, pairs=None):
        self.pairs = pairs
        self.image = image
        self.forms = forms or {}
        self._last = {}

    def codes(self, pc):
        return self.forms.get(pc) or (self.image[pc],)

    def bindings(self, starts, cells):
        """Instruction roles of mutable bytes, including variant and overlapping decodes."""
        roles = defaultdict(set)
        for pc in starts:
            for code in self.codes(pc):
                if pc in cells:
                    roles[pc].add((mnemonic(code).lower(), "opcode"))
                for offset in range(1, length(code)):
                    address = (int(pc) + offset) & 0xFFFF
                    if address not in cells:
                        continue
                    form = addressing(code)
                    if form.immediate:
                        role = "immediate"
                    elif form.relative:
                        role = "displacement"
                    elif length(code) == 3:
                        role = ("address_lo", "address_hi")[offset - 1]
                    else:
                        role = "pointer" if form.indirect else "address"
                    roles[address].add((mnemonic(code).lower(), role))
        return roles

    def layouts(self, pc):
        return tuple(addressing(op) for op in self.codes(pc))

    def indirect(self, pc):
        return all(form.indirect for form in self.layouts(pc))

    def slot(self, pc, index):
        """Return the logged access role when every opcode variant agrees."""
        roles = {
            form.slots[index] if 0 <= index < len(form.slots) else None for form in self.layouts(pc)
        }
        return roles.pop() if len(roles) == 1 else None

    def last_slots(self, facts):
        """Last slot per instruction and direction for this certificate."""
        if id(facts) not in self._last:
            last = {}
            for pc, write, i in facts.slots or ():
                key = (pc, write)
                last[key] = max(i, last.get(key, i))
            self._last[id(facts)] = last
        return self._last[id(facts)]

    def data(self, facts, pc, store):
        """Data targets, including pointer reads when not separately witnessed."""
        at = facts.accesses.get((pc, store), frozenset())
        if store or not self.indirect(pc):
            return at
        i = self.last_slots(facts).get((pc, False))
        return at if i is None or self.slot(pc, i) != "data" else facts.slots[(pc, False, i)]

    def pointer(self, pc):
        """Operand or zero-page pointer coordinates for a single addressing form."""
        lo = (pc + 1) & 0xFFFF
        if self.indirect(pc):
            return pointer_pair(next(iter(self.codes(pc))), self.image[lo])
        if all(form.absolute for form in self.layouts(pc)):
            return lo, (pc + 2) & 0xFFFF
        return ()

    def dynamic(self, paths, pcs, stored):
        """May-alias bytes, excluding a fixed pointer common to every folded copy."""
        pcs = [q for q in pcs if q is not None]
        targets = paths.addresses(pcs)
        slots = paths.slots or {}
        common = None
        for q in pcs:
            if (
                any(form.indirect != "post" for form in self.layouts(q))
                or (q + 1) & 0xFFFF in stored
            ):
                return targets
            pair = self.pointer(q)
            if common is not None and pair != common:
                return targets
            common = pair
            if not all(slots.get((q, False, i)) == {a} for i, a in enumerate(pair)):
                return targets
        if common is None:
            return targets
        data = set()
        for q in pcs:
            data.update(paths.accesses.get((q, True), ()))
            for i in range(self.last_slots(paths).get((q, False), -1) + 1):
                if self.slot(q, i) not in ("pointer-low", "pointer-high"):
                    data.update(slots.get((q, False, i), ()))
        return targets - (set(common) - data)


def missing_accesses(image, proof, forms):
    """Required reads and writes absent from a certified instruction's bus facts."""
    witnessed = {(pc, store) for pc, store, _ in proof.slots or ()}
    for state in proof.states:
        witnessed.update(state)
    for pc in sorted(proof.executed):
        codes = (proof.fetches or {}).get(pc) or forms.get(pc) or (image[pc],)
        for store, direction in ((False, "read"), (True, "write")):
            required = [code for code in codes if _requires_data(code, direction)]
            # Fetch sets include the initial byte even if overwritten before execution.
            if not required or len(required) < len(codes) and (pc, store) not in witnessed:
                continue
            points = proof.accesses.get((pc, store))
            if not points:
                modes = sorted({addressing(code).mode for code in required})
                yield pc, f"missing certified {direction} addresses ({', '.join(modes)})"
            elif not store and proof.slots is not None:
                yield from _missing_slots(proof, pc, required, points)


def _requires_data(code, direction):
    form = addressing(code)
    return "data" in form.slots and not form.jump_pointer and "data" in bus_roles(code, direction)


def _missing_slots(proof, pc, codes, points):
    if not all(addressing(code).indirect for code in codes):
        return
    for i, role in enumerate(addressing(codes[0]).slots):
        if role == "data" and any("data" in bus_roles(code, "write") for code in codes):
            continue
        at = proof.slots.get((pc, False, i))
        if not at or not at <= points:
            yield pc, f"missing certified {role} read slot {i}"


def check_bounds(access, proof, projected, certified=None):
    """Explain padding between certified points and reject unsupported endpoints."""
    for (pc, store), runs in projected.items():
        targets = access.data(proof, pc, store)
        if not targets:
            continue
        if certified is not None and certified is not proof:
            extra = targets - access.data(certified, pc, store)
            if extra and any(lo <= a < end for lo, end in runs for a in extra):
                direction = "write" if store else "read"
                yield pc, True, f"synthetic paths extend certified {direction} addresses"
        bases = {
            base
            for i in range(access.last_slots(proof).get((pc, store), -1) + 1)
            for base, _ in (proof.bases or {}).get((pc, store, i), ())
        }
        spans = union((base, base + BYTE_MAX + 1) for base in bases)
        for lo, end in runs:
            if lo not in targets or end - 1 not in targets:
                if all(form.index is not None for form in access.layouts(pc)) and any(
                    low <= lo and end <= high for low, high in spans
                ):
                    yield pc, True, f"byte indices at certified bases cover [{lo:#x}, {end:#x})"
                    continue
                direction = "write" if store else "read"
                yield pc, False, f"uncertified {direction} bound [{lo:#x}, {end:#x})"
            elif end - lo > len(targets) or any(a not in targets for a in range(lo, end)):
                yield pc, True, f"contiguous hull of sparse certified addresses [{lo:#x}, {end:#x})"

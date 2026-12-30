"""Instruction-level memory facts shared by scratch, optimization and emission."""

from deity_informant_6502.isa import OPCODES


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

    def modes(self, pc):
        """Addressing modes over all lifted opcode variants."""
        return {OPCODES[op][1] for op in self.forms.get(pc, (self.image[pc],))}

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
        if store or not self.modes(pc) <= {"indx", "indy"}:
            return at
        i = self.last_slots(facts).get((pc, False))
        return at if i is None or i < 2 else facts.slots[(pc, False, i)]

    def pointer(self, pc):
        """Operand or zero-page pointer coordinates for a single addressing form."""
        modes = self.modes(pc)
        if modes <= {"indx", "indy"}:
            base = self.image[(pc + 1) & 0xFFFF]
            return base, (base + 1) & 255
        if modes <= {"abs", "absx", "absy"}:
            return (pc + 1) & 0xFFFF, (pc + 2) & 0xFFFF
        return ()

    def dynamic(self, paths, pcs, stored):
        """May-alias bytes, excluding a fixed pointer common to every folded copy."""
        pcs = [q for q in pcs if q is not None]
        targets = paths.addresses(pcs)
        slots = paths.slots or {}
        common = None
        for q in pcs:
            if self.modes(q) != {"indy"} or (q + 1) & 0xFFFF in stored:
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
            for i in range(2, self.last_slots(paths).get((q, False), 1) + 1):
                data.update(slots.get((q, False, i), ()))
        return targets - (set(common) - data)

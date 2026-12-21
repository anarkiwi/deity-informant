"""Dependence between operations over a common set of disjoint storage cells."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Effects:
    """Conservative access sets. Barriers include unknown and ordered effects."""

    reads: frozenset = frozenset()
    writes: frozenset = frozenset()
    barrier: bool = False

    def conflicts(self, other):
        """Cells with a possible flow, anti or output dependence."""
        return (
            (self.writes & other.reads) | (self.reads & other.writes) | (self.writes & other.writes)
        )

    def independent(self, other):
        """Whether the memory effects commute, assuming control independence."""
        return not (self.barrier or other.barrier or self.conflicts(other))


def propagate_writes(writes, callers):
    """Close direct may-write sets over a reverse call graph, including cycles."""
    pending = {name for name in writes if writes[name]}
    while pending:
        callee = pending.pop()
        for name in callers.get(callee, ()):
            if not writes[callee] <= writes[name]:
                writes[name] |= writes[callee]
                pending.add(name)
    return writes

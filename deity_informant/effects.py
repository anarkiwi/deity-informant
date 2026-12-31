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


def propagate(facts, parents):
    """Union facts into every upstream node until no edge adds information."""
    pending = {node for node, values in facts.items() if values}
    while pending:
        node = pending.pop()
        for parent in parents.get(node, ()):
            if not facts[node] <= facts[parent]:
                facts[parent] |= facts[node]
                pending.add(parent)
    return facts


def propagate_writes(writes, callers):
    """Close direct may-write sets over a reverse call graph, including cycles."""
    return propagate(writes, callers)

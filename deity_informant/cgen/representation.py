"""DI's physical storage decisions before presentation names and C printing."""

from dataclasses import dataclass

from . import header, units


@dataclass(frozen=True, slots=True)
class Placement:
    """Address and folded offsets of one placed block."""

    block: int
    address: int
    anchor: str
    unfolded: tuple

    def record(self):
        """The placement used by the header and reported to the caller."""
        return {"addr": self.address, "object": self.anchor, "unfolded": dict(self.unfolded)}


@dataclass(frozen=True, slots=True)
class State:
    """Physical runs, object extents and optional target addresses for one initialization."""

    packs: tuple
    extents: tuple
    placed: tuple[Placement, ...] | None

    @classmethod
    def plan(cls, mod, names, accesses, placed):
        """Resolve each state's layout independently of the order headers are written."""
        mem = mod.mem
        packs, extents = (
            header.state_packs(mem, mod, names, accesses) if accesses is not None else ({}, {})
        )
        addresses = None
        if placed:
            addresses = tuple(
                Placement(b, row["addr"], row["object"], tuple(row["unfolded"].items()))
                for b, row in header.placement(mem, mod, packs, extents).items()
            )
        return cls(
            tuple((block, tuple(runs)) for block, runs in packs.items()),
            tuple(extents.items()),
            addresses,
        )

    def layout(self):
        """Materialize independent tables for a header."""
        at = None if self.placed is None else {p.block: p.record() for p in self.placed}
        return dict(self.packs), dict(self.extents), at


@dataclass(frozen=True, slots=True)
class Plan:
    """Internal storage contract shared by every entry and every output mode."""

    references: frozenset[str]
    helpers: frozenset[str]
    regions: tuple[int, ...]
    used: frozenset[str]
    frozen: frozenset[str]
    states: tuple[State, ...]

    @classmethod
    def build(cls, mod, text, placed):
        """Check site coverage on original names, then freeze every storage footprint."""
        unsited = set()
        names = units.references(text.parts, unsited=unsited)
        if text.states:
            header.check_sited(mod, unsited)
        if mod.proof is not None:
            mod.mem.direct.update(mod.one_run_blocks())
        return cls(
            names,
            frozenset(text.helpers),
            tuple(text.regions),
            frozenset(text.used),
            frozenset(text.frozen),
            tuple(State.plan(mod, names, accesses, placed) for accesses in text.states or (None,)),
        )

    def layout(self, index):
        """Unpacked translations use the same whole blocks for every state."""
        return self.states[index if len(self.states) > 1 else 0].layout()

"""Caller-supplied names for program data, independent of analysis extents."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from numbers import Integral


@dataclass(frozen=True)
class Enum:
    """Optional labels for a table's index or byte values."""

    name: str
    values: dict


@dataclass(frozen=True)
class Table:
    """An ordered set of bytes, possibly addressed from below its first element."""

    address: int
    length: int
    name: str
    stride: int = 1
    before: int = 0
    points: str = ""
    values: Enum | None = None
    index: Enum | None = None

    @property
    def places(self):
        return range(self.address, self.address + self.length * self.stride, self.stride)

    def spelled(self, k):
        half = self.name[-3:] if self.name.endswith(("_lo", "_hi")) else ""
        suffix = f"_at{k}" if k > 0 else f"_less{-k}" if k else ""
        return self.name.removesuffix(half) + suffix + half


def _table(entry):
    if isinstance(entry, Mapping):
        table = Table(**entry)
    elif hasattr(entry, "address"):
        table = Table(
            entry.address,
            entry.length,
            entry.name,
            **{
                key: getattr(entry, key)
                for key in ("stride", "before", "points", "values", "index")
                if hasattr(entry, key)
            },
        )
    else:
        table = Table(*entry)
    numbers = (table.address, table.length, table.stride, table.before)
    if not all(isinstance(n, Integral) for n in numbers) or not (
        0 <= table.before <= table.address
        and table.length > 0
        and table.stride > 0
        and table.places[-1] <= 65535
    ):
        raise ValueError(f"invalid layout extent for {table.name!r}")
    name = table.name
    if not isinstance(name, str) or not (name.isascii() and name.isidentifier()) or name[0] == "_":
        raise ValueError(f"invalid layout name {table.name!r}")
    return table


class Layout:
    """Resolve overlaps by nearest covering origin, retaining exact backing identities."""

    def __init__(self, tables):
        self.tables = tuple(map(_table, tables))
        if len({t.name for t in self.tables}) != len(self.tables) or len(
            {t.address for t in self.tables}
        ) != len(self.tables):
            raise ValueError("two layout tables have one name or one address")
        self.storage = {}
        self.views = {}
        self.taken = set()

    def locate(self, address):
        possible = (
            t
            for t in self.tables
            if address in t.places or t.address - t.before <= address < t.address
        )
        table = min(possible, key=lambda t: (abs(address - t.address), t.address), default=None)
        if not table:
            return None
        return table, (
            table.places.index(address) if address >= table.address else address - table.address
        )

    def _physical(self, obj):
        if obj.origins or (obj.lane and obj.lane.points):
            return None
        found = self.locate(obj.low)
        if not found:
            return None
        table, k = found
        step = obj.lane.step if obj.lane else 1
        if k < 0 or obj.high not in table.places or (obj.size > 1 and step != table.stride):
            return None
        return table.spelled(k)

    def bind(self, mod, storage, reserved):
        """Rename whole physical objects once all coalescing and per-state windows are known."""
        self.taken = reserved
        reserved.update(obj.name for obj in storage.values())
        reserved.update(("mlir_state", "io_bus_read", "io_bus_write"))
        renamed = {}
        for obj in dict.fromkeys(storage.values()):
            name = self._physical(obj)
            if not name or name in reserved or mod.mem.io[obj.low : obj.high + 1].any():
                continue
            reserved.add(name)
            self.storage[obj.name] = name
            renamed[obj] = replace(obj, name=name)
        for op, obj in storage.items():
            storage[op] = renamed.get(obj, obj)
        mod.scalar_accesses = {
            op: tuple(renamed.get(obj, obj) for obj in objects)
            for op, objects in mod.scalar_accesses.items()
        }
        mod.padding = {self.storage.get(name, name): v for name, v in mod.padding.items()}

    def view(self, base, cells, *, stride=None):
        """Return a name only if every witnessed byte belongs to the declared slice."""
        found = self.locate(base)
        if not found or not cells:
            return None
        table, k = found
        if (stride is not None and table.stride != stride) or not all(
            a in table.places or (k < 0 and base <= a < table.address) for a in cells
        ):
            return None
        name = table.spelled(k)
        if name in self.taken:
            return None
        self.taken.add(name)
        self.views[name] = int(base)
        return name

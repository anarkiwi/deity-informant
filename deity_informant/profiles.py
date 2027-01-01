"""Declarative machine maps for lifting and observing flat instruction programs."""

from dataclasses import dataclass, replace
from functools import cached_property
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal, NamedTuple

import msgspec
import numpy as np
from deity_informant_analysis import masks

from .devices import Model, Named, ValuePart

_Address = Annotated[int, msgspec.Meta(ge=0, le=65535)]
_End = Annotated[int, msgspec.Meta(ge=1, le=65536)]
_Name = Annotated[str, msgspec.Meta(pattern=r"^[A-Za-z_][A-Za-z_0-9]*$")]


class _Space(msgspec.Struct, forbid_unknown_fields=True):
    volatile: tuple[tuple[_Address, _End], ...] = ()
    regions: tuple[tuple[_Address, _End, _Name], ...] = ()
    mirrors: tuple[tuple[_Address, _End, _End], ...] = ()
    registers: tuple[tuple[_Address, _Name], ...] = ()
    groups: tuple[tuple[_Address, _End, _End, _Name, tuple[_Name, ...]], ...] = ()
    parts: tuple[tuple[_Name, _Name, int, int, int], ...] = ()
    fields: tuple[tuple[_Name, _Name, int], ...] = ()
    fixed: frozenset[_Name] = frozenset()
    banks: dict[_Name, tuple[_Address, _End]] = {}
    decode: tuple[tuple[_Address, _Address, _Name | None, _Name | None], ...] = ()
    latches: tuple[tuple[_Name, _Name, tuple[_Name, ...]], ...] = ()


class _Document(msgspec.Struct, forbid_unknown_fields=True):
    version: Literal[1]
    source: str
    spaces: dict[Literal["memory", "port"], _Space]


class Event(NamedTuple):
    """A named byte access at its original bus address."""

    space: str
    address: int
    direction: str
    value: int
    name: str
    index: int | None


def _fields(rows):
    """Disjoint named masks in physical register bit positions."""
    fields = {}
    for reg, name, mask in rows:
        packed = fields.setdefault(reg, {})
        if name in packed or not 1 <= mask <= 255 or any(mask & m for m in packed.values()):
            raise ValueError("invalid register bit field")
        packed[name] = mask
    return {reg: tuple(packed.items()) for reg, packed in fields.items()}


def _compile(spec):
    for ranges in (spec.volatile, spec.mirrors, spec.regions):
        end = 0
        for lo, hi, *_ in sorted(ranges):
            if lo < end or lo >= hi:
                raise ValueError("overlapping or empty ranges")
            end = hi
    if any(width > hi - lo for lo, hi, width in spec.mirrors):
        raise ValueError("oversize mirror")
    parts = {}
    for field, name, width, shift, mask in spec.parts:
        if (
            field in parts
            or not 0 <= shift < width <= 16
            or not 1 <= mask <= 255
            or (mask << shift) >= (1 << width)
        ):
            raise ValueError("invalid register part")
        parts[field] = ValuePart(name, width, shift, mask)
    names = {}
    packed = _fields(spec.fields)

    def add(reg):
        if reg.addr in names or reg.addr > 65535:
            raise ValueError("overlapping or out-of-range register")
        names[reg.addr] = reg._replace(
            fields=packed.get(reg.name, ()), fixed=reg.name in spec.fixed
        )

    for addr, name in spec.registers:
        add(Named(name, None, addr, part=parts.get(name)))
    for base, stride, count, selector, fields in spec.groups:
        if not fields or len(fields) > stride or base + (count - 1) * stride + len(fields) > 65536:
            raise ValueError("invalid register group")
        for offset, name in enumerate(fields):
            for i in range(count):
                add(Named(name, i, base + offset, stride, selector, parts.get(name)))
    if (parts.keys() | packed.keys() | spec.fixed) - {reg.name for reg in names.values()}:
        raise ValueError("unknown register name")
    for base, size in spec.banks.values():
        if base + size > 65536 or base not in names:
            raise ValueError("invalid bank geometry")
    rules = {"read": [], "write": []}
    for mask, match, read, write in spec.decode:
        if match & ~mask or not (read or write):
            raise ValueError("invalid address decode")
        for direction, name in (("read", read), ("write", write)):
            if not name:
                continue
            if any(not ((match ^ v) & mask & m) for m, v, _ in rules[direction]):
                raise ValueError("ambiguous address decode")
            rules[direction].append((mask, match, Named(name, None, match)))
    known = {r.name for r in names.values()} | {r.name for rs in rules.values() for *_, r in rs}
    if any(not {select, data} <= known for select, data, _ in spec.latches):
        raise ValueError("unknown latch register")
    return Space(
        Model({}, mirrors=spec.mirrors, names=names.get),
        spec.volatile,
        spec.regions,
        spec.banks,
        rules,
        spec.latches,
    )


@dataclass(frozen=True)
class Space:
    """Canonical registers and direction-dependent partial address decoding."""

    model: Model
    ranges: tuple
    regions: tuple
    banks: dict
    rules: dict
    latches: tuple = ()

    @cached_property
    def volatile(self):
        """Half-open device ranges including partially decoded ports and extra banks."""
        if not self.rules["read"] and not self.rules["write"] and not self.model.extra_banks:
            return self.ranges
        selected = np.zeros(65536, bool)
        for lo, hi in self.ranges:
            selected[lo:hi] = True
        for _, size, base in self.model.extra_banks:
            selected[base : base + size] = True
        indices = np.arange(65536, dtype=np.uint16)
        for rules in self.rules.values():
            for mask, match, _ in rules:
                selected |= (indices & mask) == match
        return tuple((a, a + n) for a, n in masks.runs(selected))

    def region(self, address):
        """Return the enclosing region and byte offset, if described."""
        return next(
            ((name, address - lo) for lo, hi, name in self.regions if lo <= address < hi), None
        )

    def resolve(self, address, direction):
        reg = self.model.names(self.model.canon(address))
        if reg:
            return reg
        return next(
            (r for mask, match, r in self.rules[direction] if address & mask == match), None
        )


@dataclass(frozen=True)
class Profile:
    """Static register identities, address spaces and storage regions."""

    source: str
    spaces: dict[str, Space]

    def with_banks(self, bank, extras, *, space="memory"):
        """Add independent device instances at explicit physical addresses."""
        spec = self.spaces[space]
        primary, size = spec.banks[bank]
        extras = tuple(extras)
        if not extras:
            return self
        for base in extras:
            if any(spec.model.names(addr) for addr in range(base, base + size)):
                raise ValueError("device bank overlaps a register")
        model = spec.model.with_banks(primary, size, extras)
        return replace(self, spaces={**self.spaces, space: replace(spec, model=model)})

    def resolve(self, space, address, direction):
        """Look up a register without changing the physical address used by the CPU."""
        if direction not in ("read", "write") or not 0 <= address < 65536:
            raise ValueError("invalid bus access")
        if spec := self.spaces.get(space):
            return spec.resolve(address, direction)
        return None

    def observe(self, record):
        """Build a Program.run observer for accesses to named registers.

        An access through a latched register takes the name its last selection gives it. The
        selection lasts as long as the observer, so one observer can follow several calls.
        """
        selects, windows, selected = {}, {}, {}
        for space, spec in self.spaces.items():
            for select, data, names in spec.latches:
                selects[space, select] = space, data
                windows[space, data] = names

        def visit(_site, access, address, value):
            if access is None or access.direction == "fetch":
                return
            space = "port" if access.role == "port" else "memory"
            if reg := self.resolve(space, address, access.direction):
                key = space, reg.name
                name, latch = reg.name, selected.get(key)
                if latch is not None and latch < len(windows[key]):
                    name = windows[key][latch]
                elif key in selects and access.direction == "write":
                    selected[selects[key]] = value
                record(Event(space, address, access.direction, value, name, reg.index))

        return visit


def _decode(data):
    doc = msgspec.json.decode(data, type=_Document)
    if not doc.spaces:
        raise ValueError("machine has no address spaces")
    return Profile(doc.source, {k: _compile(v) for k, v in doc.spaces.items()})


def load(path):
    """Load a versioned machine profile from a JSON file."""
    return _decode(Path(path).read_bytes())


def builtin(name):
    """Load a packaged machine profile."""
    if not name.isidentifier():
        raise ValueError("invalid profile name")
    return _decode(files("deity_informant").joinpath("data", name + ".json").read_bytes())

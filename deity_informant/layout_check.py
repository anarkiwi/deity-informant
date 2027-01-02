"""Check that generated C keeps every byte of the original program where the program has it.

The lift's places are compiled with the generated units into a table of pointers, and
:func:`check` compares the memory behind them with a reference machine and judges the layout
from the pointers and the object files alone (``docs/layout-check.md``).
"""

from __future__ import annotations

import _ctypes
import ctypes
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from elftools.elf.constants import SH_FLAGS
from elftools.elf.elffile import ELFFile

from . import shared

__all__ = [
    "ACCOUNTING",
    "EXEMPT",
    "REASONS",
    "STALE",
    "Boundary",
    "Filler",
    "Finding",
    "LayoutError",
    "Place",
    "Program",
    "Report",
    "Trace",
    "check",
    "claims",
    "table",
]

#: Why the C may lack a byte of the program, and what the reference run must show of the byte.
REASONS = {
    "code": "an instruction byte that no data access takes",
    "untouched": "no instruction fetches, reads or writes it",
    "folded": "read and never written, so its value is a literal",
    "promoted": "every call writes it before reading it, so it lives in locals",
    "dead": "written and never read",
    "device": "a device register",
}
#: Why a C object of the generated units may hold no byte of the program.
EXEMPT = {
    "state": "machine state that has no address, such as CPU registers",
    "host": "storage of the host interface",
    "derived": "a read-only constant the lift computed, such as an index map",
    "table": "the place table",
}
#: The reasons under which a byte the C does hold may differ from the reference.
STALE = ("promoted", "dead")
_CODES = {name: n for n, name in enumerate(REASONS, 1)}
_FILLER = 0xFFFFFFFF
_TABLE, _COUNT = "di_places", "di_place_count"
#: Flags of the build whose objects are counted: each C object keeps a symbol and a section.
ACCOUNTING = (
    "-O0",
    "-fno-jump-tables",
    "-fdata-sections",
    "-fno-common",
    "-fno-asynchronous-unwind-tables",
)


class LayoutError(AssertionError):
    """The C does not keep the program's layout."""


@dataclass(frozen=True)
class Place:
    """``count`` bytes of the C object ``expr`` from its byte ``offset``: byte ``i`` is the
    program's byte at ``address + i * stride`` of ``bank`` in ``space``."""

    expr: str
    offset: int
    space: str
    bank: int
    address: int
    count: int
    stride: int = 1


@dataclass(frozen=True)
class Filler:
    """``count`` bytes of the C object ``expr`` from ``offset`` that stand for no byte of the
    program. They hold zero throughout."""

    expr: str
    offset: int
    count: int


@dataclass(frozen=True)
class Boundary:
    """The reference machine's memory where the C is compared with it, by space and bank."""

    memory: Mapping[tuple[str, int], np.ndarray]
    label: str = ""


class Trace:
    """The accesses of the reference run, by space and bank: the bytes it fetches as
    instructions, reads, writes, and reads in a call before that call wrote them."""

    def __init__(self, spaces):
        def masks():
            return {key: np.zeros(size, bool) for key, size in spaces.items()}

        self.fetched, self.read, self.written, self.exposed = masks(), masks(), masks(), masks()
        self._stamp = {key: np.zeros(size, np.uint32) for key, size in spaces.items()}
        self._call = 0

    def call(self):
        """Begin a call of an entry."""
        self._call += 1

    def fetch(self, key, address):
        self.fetched[key][address] = True

    def load(self, key, address):
        self.read[key][address] = True
        if self._stamp[key][address] != self._call:
            self.exposed[key][address] = True

    def store(self, key, address):
        self.written[key][address] = True
        self._stamp[key][address] = self._call

    def violated(self, key):
        """Per reason of :data:`REASONS`, the addresses of ``key`` the run denies it to."""
        read, written = self.read[key], self.written[key]
        touched = read | written
        return {
            "code": touched,
            "untouched": touched | self.fetched[key],
            "folded": written,
            "promoted": self.exposed[key],
            "dead": read,
        }


def claims(size, *, code, device, read, written):
    """The reason each of ``size`` addresses could be absent for, from the lift's own facts:
    masks of its instruction bytes, device registers and the bytes its accesses read and write.
    The result indexes :data:`REASONS` from one."""
    out = np.full(size, _CODES["untouched"], np.uint8)
    out[code] = _CODES["code"]
    out[read] = _CODES["folded"]
    out[written] = _CODES["dead"]
    out[read & written] = _CODES["promoted"]
    out[device] = _CODES["device"]
    return out


@dataclass(frozen=True)
class Program:
    """The generated C of one start state and what the lift says of it.

    ``units`` are the C files as shipped, ``table`` the one the place table is compiled into
    and ``host`` files linked but not counted. ``spaces`` sizes each ``(space, bank)``, over which
    ``claims``, ``code`` and ``device`` are arrays. ``exempt`` maps C objects to :data:`EXEMPT`.
    """

    units: Sequence[Path]
    table: Path
    places: Sequence[Place]
    spaces: Mapping[tuple[str, int], int]
    claims: Mapping[tuple[str, int], np.ndarray]
    code: Mapping[tuple[str, int], np.ndarray]
    device: Mapping[tuple[str, int], np.ndarray]
    exempt: Mapping[str, str] = field(default_factory=dict)
    filler: Sequence[Filler] = ()
    host: Sequence[Path] = ()
    flags: Sequence[str] = shared.CFLAGS


@dataclass(frozen=True)
class Finding:
    """One broken rule: its name, the space and bank, and the addresses or objects."""

    rule: str
    key: tuple[str, int] | None
    where: tuple
    detail: str = ""

    def __str__(self):
        at = ", ".join(f"{a:#x}" if isinstance(a, int) else str(a) for a in self.where[:8])
        more = f" and {len(self.where) - 8} more" if len(self.where) > 8 else ""
        space = "" if self.key is None else f" {self.key[0]}:{self.key[1]}"
        return f"{self.rule}{space}: {at}{more}" + (f" ({self.detail})" if self.detail else "")


@dataclass
class Report:
    """What :func:`check` found. ``omitted`` and ``stale`` count bytes by reason, ``exempt``
    is ``{object: (reason, bytes)}``, ``compiler`` the data objects only the shipped build has
    and ``elided`` the C objects it dropped."""

    findings: list[Finding] = field(default_factory=list)
    omitted: Counter = field(default_factory=Counter)
    stale: Counter = field(default_factory=Counter)
    exempt: dict = field(default_factory=dict)
    compiler: dict = field(default_factory=dict)
    elided: dict = field(default_factory=dict)
    stored: int = 0
    boundaries: int = 0

    @property
    def rules(self):
        """The broken rules, each once."""
        return sorted({finding.rule for finding in self.findings})

    def where(self, rule):
        """The addresses or objects that break ``rule``."""
        return sorted({a for f in self.findings if f.rule == rule for a in f.where})

    def add(self, rule, key, where, detail=""):
        where = tuple(where.tolist() if isinstance(where, np.ndarray) else where)
        if where:
            self.findings.append(Finding(rule, key, where, detail))

    def verify(self):
        """Raise :class:`LayoutError` listing the findings, if any."""
        if self.findings:
            raise LayoutError("\n".join(map(str, self.findings)))
        return self


def table(program):
    """The C of the place table: the unit it is compiled with and a row per place."""
    names = {key: n for n, key in enumerate(program.spaces)}
    objects = {expr: n for n, expr in enumerate(dict.fromkeys(p.expr for p in program.places))}
    rows = [
        f"{{(const unsigned char *)&({p.expr}) + {p.offset}u, {names[p.space, p.bank]}u, "
        f"{p.address}u, {p.count}u, {p.stride}u, {objects[p.expr]}u}},"
        for p in program.places
    ]
    rows += [
        f"{{(const unsigned char *)&({f.expr}) + {f.offset}u, {_FILLER}u, 0u, {f.count}u, 0u, 0u}},"
        for f in program.filler
    ]
    return "\n".join(
        [
            f'#include "{Path(program.table).name}"',
            "#include <stdint.h>",
            "struct di_place {",
            "  const unsigned char *at;",
            "  uint32_t space, address, count, stride, object;",
            "};",
            f"const struct di_place {_TABLE}[] = {{",
            *rows,
            "{0, 0u, 0u, 0u, 0u, 0u}};",
            f"const uint32_t {_COUNT} = {len(rows)}u;",
            "",
        ]
    )


class _Row(ctypes.Structure):
    _fields_ = [
        ("at", ctypes.c_void_p),
        ("space", ctypes.c_uint32),
        ("address", ctypes.c_uint32),
        ("count", ctypes.c_uint32),
        ("stride", ctypes.c_uint32),
        ("object", ctypes.c_uint32),
    ]


def _data(section):
    flags = section["sh_flags"]
    return (
        section["sh_type"] in ("SHT_PROGBITS", "SHT_NOBITS")
        and flags & SH_FLAGS.SHF_ALLOC
        and not flags & SH_FLAGS.SHF_EXECINSTR
        and section["sh_size"]
    )


def _objects(path):
    """The data objects of an ELF file as ``[(name, address, size, writable)]`` and the count
    of bytes in its data sections that no object covers."""
    with open(path, "rb") as stream:
        elf = ELFFile(stream)
        sections = {n: s for n, s in enumerate(elf.iter_sections()) if _data(s)}
        cover = {n: np.zeros(s["sh_size"], bool) for n, s in sections.items()}
        relocatable = elf["e_type"] == "ET_REL"
        out = []
        for symbol in elf.get_section_by_name(".symtab").iter_symbols():
            section = sections.get(symbol["st_shndx"])
            if symbol["st_info"]["type"] != "STT_OBJECT" or section is None:
                continue
            start = symbol["st_value"] - (0 if relocatable else section["sh_addr"])
            cover[symbol["st_shndx"]][start : start + symbol["st_size"]] = True
            writable = bool(section["sh_flags"] & SH_FLAGS.SHF_WRITE)
            out.append((symbol.name, symbol["st_value"], symbol["st_size"], writable))
    return out, sum(int((~mask).sum()) for mask in cover.values())


def _compile(sources, out, flags):
    subprocess.run(["gcc", *flags, "-o", str(out), *map(str, sources)], timeout=120, check=True)
    return out


def _object(source, out, flags):
    return _compile([source], out, ["-c", *(f for f in flags if f != "-shared")])


def _sizes(objects):
    return {name: size for name, _, size, _ in objects}


def _account(program, work, report):
    """Count the C objects of the units as ``{name: (size, writable)}``, and compare the
    shipped build of each unit with the count."""
    counted = {}
    for n, unit in enumerate(program.units):
        stem = work / f"unit{n}"
        flags = (*program.flags, *ACCOUNTING)
        objects, anonymous = _objects(_object(unit, stem.with_suffix(".count.o"), flags))
        if anonymous:
            report.add("anonymous", None, (Path(unit).name,), f"{anonymous} bytes have no object")
        shipped = _sizes(_objects(_object(unit, stem.with_suffix(".o"), program.flags))[0])
        sizes = _sizes(objects)
        resized = sorted(k for k in sizes.keys() & shipped.keys() if sizes[k] != shipped[k])
        report.add("symbols", None, resized, "the shipped build sizes the object otherwise")
        report.compiler.update({k: v for k, v in shipped.items() if k not in sizes})
        report.elided.update({k: v for k, v in sizes.items() if k not in shipped})
        report.add("symbols", None, sorted(sizes.keys() & counted.keys()), "defined in two units")
        counted.update({name: (size, writable) for name, _, size, writable in objects})
    return counted


class _Map:
    """The place table of a loaded library, a row per byte: its pointer, the index of its
    space, its address, the symbol it lies in, its byte there and the object its row names."""

    def __init__(self, program, lib, library, counted, report):
        count = ctypes.c_uint32.in_dll(lib, _COUNT).value
        rows = (_Row * (count + 1)).in_dll(lib, _TABLE)
        found = [row for row in _objects(library)[0] if row[0] in counted or row[0] == _TABLE]
        stated = next(address for name, address, _, _ in found if name == _TABLE)
        bias = ctypes.addressof(rows) - stated
        self.names = [name for name, _, _, _ in found]
        starts = np.array([address + bias for _, address, _, _ in found], np.uint64)
        sizes = np.array([size for _, _, size, _ in found], np.uint64)
        order = np.argsort(starts)
        starts, sizes = starts[order], sizes[order]
        at = np.array([row.at or 0 for row in rows[:count]], np.uint64)
        counts = np.array([row.count for row in rows[:count]], np.int64)
        which = np.repeat(np.arange(count), counts)
        step = np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts)
        self.rows = [(int(a), int(n)) for a, n in zip(at, counts)]
        self.pointer = at[which] + step.astype(np.uint64)
        self.space = np.array([row.space for row in rows[:count]], np.int64)[which]
        stride = np.array([row.stride for row in rows[:count]], np.int64)[which]
        self.address = np.array([row.address for row in rows[:count]], np.int64)[which]
        self.address += step * stride
        self.object = np.array([row.object for row in rows[:count]], np.int64)[which]
        slot = np.searchsorted(starts, self.pointer, side="right") - 1
        self.inside = (self.pointer - starts[slot]).astype(np.int64)
        inside = (slot >= 0) & (self.inside < sizes[slot].astype(np.int64))
        self.symbol = np.where(inside, order[slot], -1)
        self.filler = self.space == _FILLER
        self.keys = list(program.spaces)
        size = np.array([*program.spaces.values(), 0], np.int64)
        report.add("table", None, np.flatnonzero(~inside), "a row points outside every C object")
        wild = ~self.filler & (self.address >= size[np.minimum(self.space, len(self.keys))])
        report.add("table", None, np.flatnonzero(wild), "a row names an address outside its space")
        self.valid = inside & ~wild
        report.stored = int((self.valid & ~self.filler).sum())

    def read(self):
        """The bytes the rows point at."""
        return np.frombuffer(b"".join(ctypes.string_at(a, n) for a, n in self.rows), np.uint8)

    def of(self, key):
        """The bytes of one space and bank."""
        return np.flatnonzero(self.valid & (self.space == self.keys.index(key)))


def _complete(program, layout, counted, report):
    """Every C object of the units is covered by rows or exempt."""
    exempt = {**program.exempt, _TABLE: "table", _COUNT: "table"}
    covered = {
        layout.names[n]: np.unique(layout.inside[layout.valid & (layout.symbol == n)])
        for n in np.unique(layout.symbol[layout.valid])
    }
    for name, reason in exempt.items():
        if reason not in EXEMPT:
            raise ValueError(f"{name}: {reason} is not a reason to exempt a C object")
        if name in counted:
            report.exempt[name] = reason, counted[name][0]
            if reason == "derived" and counted[name][1]:
                report.add("writable", None, (name,), "a derived constant is writable")
    described = sorted(exempt.keys() & covered.keys())
    report.add("described", None, described, "an exempt object has rows")
    for name, (size, _) in counted.items():
        if name in exempt:
            continue
        if name not in covered:
            report.add("undescribed", None, (name,), f"{size} bytes")
        elif len(covered[name]) != size:
            missing = np.setdiff1d(np.arange(size), covered[name])
            report.add("uncovered", None, (name,), f"bytes {missing.tolist()[:8]} of {size}")


def _between(code, low, high):
    """Whether every address strictly between each ``low`` and ``high`` is an instruction byte."""
    total = np.concatenate(([0], np.cumsum(code, dtype=np.int64)))
    return total[high] - total[low + 1] == high - low - 1


def _placement(program, layout, report, diverged):
    """Decide from the pointers whether the rows keep the program's order and adjacency."""
    for key in layout.keys:
        rows = layout.of(key)
        if not rows.size:
            continue
        address, pointer, symbol = layout.address[rows], layout.pointer[rows], layout.symbol[rows]
        pairs = np.unique(np.stack([address.astype(np.uint64), pointer]), axis=1)
        places, per_place = np.unique(pairs[0], return_counts=True)
        copies = places[per_place > 1].astype(np.int64)
        apart = np.isin(copies, diverged.get(key, ()))
        report.add("copied", key, copies[apart], "one place in two C bytes that differ")
        report.add("mirrored", key, copies[~apart], "one place in two C bytes kept equal")
        pointers, per_pointer = np.unique(pairs[1], return_counts=True)
        shared_at = np.isin(pairs[1], pointers[per_pointer > 1])
        aliased = np.unique(pairs[0][shared_at]).astype(np.int64)
        report.add("aliased", key, aliased, "one C byte for two places")
        order = np.argsort(address, kind="stable")
        first = order[np.concatenate(([True], np.diff(address[order]) != 0))]
        a, b = first[:-1], first[1:]
        adjacent = address[b] - address[a] == 1
        a, b = a[adjacent], b[adjacent]
        same = symbol[a] == symbol[b]
        report.add("split", key, address[a][~same], "the next byte is in another C object")
        apart = same & (pointer[b] - pointer[a] != 1)
        report.add("moved", key, address[a][apart], "the next byte is not the next C byte")
        named = layout.object[rows]
        order = np.lexsort((pointer, named))
        a, b = order[:-1], order[1:]
        run = (named[a] == named[b]) & (pointer[b] - pointer[a] == 1)
        low, high = address[a[run]], address[b[run]]
        back = high < low
        report.add("moved", key, low[back], "the next byte of the object is an earlier place")
        lane = high - low > 1
        packed = ~_between(np.asarray(program.code[key], bool), low[lane], high[lane])
        report.add("packed", key, low[lane][packed], "the bytes skipped are not instructions")


def _omissions(program, layout, trace, report, stale):
    """Every byte the C lacks has a reason, and the reference run bears each reason out."""
    for key, size in program.spaces.items():
        stored = np.zeros(size, bool)
        stored[layout.address[layout.of(key)]] = True
        stated = np.asarray(program.claims[key], np.uint8)
        violated = trace.violated(key)
        violated["device"] = ~np.asarray(program.device[key], bool)
        wrong = np.zeros(size, bool)
        for name, mask in violated.items():
            claimed = stated == _CODES[name]
            wrong |= claimed & mask
            report.add(name, key, np.flatnonzero(claimed & mask & ~stored), REASONS[name])
            report.omitted[name] += int((claimed & ~stored).sum())
        report.add("unlisted", key, np.flatnonzero(~stored & (stated == 0)))
        differs = stale.get(key, np.zeros(size, bool))
        allowed = np.isin(stated, [_CODES[name] for name in STALE]) & ~wrong
        report.add("running", key, np.flatnonzero(differs & ~allowed))
        for name in STALE:
            report.stale[name] += int((differs & allowed & (stated == _CODES[name])).sum())


def _differing(layout, rows, got):
    """The addresses among ``rows`` that two C bytes hold with different values."""
    order = np.lexsort((got[rows], layout.address[rows]))
    a, b = rows[order[:-1]], rows[order[1:]]
    return layout.address[a][(layout.address[a] == layout.address[b]) & (got[a] != got[b])]


def check(
    program: Program,
    drive: Callable[[ctypes.CDLL, Trace], Iterable[Boundary]],
    work: Path,
) -> Report:
    """Build ``program`` with its place table in the directory ``work`` and check its layout.

    ``drive(library, trace)`` yields the reference's memory before any call, then after each
    call it makes of the library and the reference alike. It reports the reference's accesses
    of a call to ``trace`` after ``trace.call()``.
    """
    report, work = Report(), Path(work)
    counted = _account(program, work, report)
    source = work / "di_places.c"
    source.write_text(table(program), encoding="utf-8")
    flags = (*program.flags, f"-I{Path(program.table).resolve().parent}")
    with_table = _sizes(_objects(_object(source, work / "di_places.o", flags))[0])
    alone = _sizes(_objects(work / f"unit{list(program.units).index(program.table)}.o")[0])
    changed = sorted(k for k, v in alone.items() if with_table.get(k) != v)
    report.add("symbols", None, changed, "the unit differs once the table is compiled into it")
    others = [unit for unit in program.units if unit != program.table]
    library = _compile([source, *others, *program.host], shared.fresh(work / "di_places.so"), flags)
    trace, stale, diverged = Trace(program.spaces), {}, {}
    lib = ctypes.CDLL(str(library))
    try:
        layout = _Map(program, lib, library, counted, report)
        _complete(program, layout, counted, report)
        for n, boundary in enumerate(drive(lib, trace)):
            got = layout.read()
            report.boundaries += 1
            report.add("filler", None, np.flatnonzero(layout.filler & layout.valid & (got != 0)))
            for key, size in program.spaces.items():
                rows = layout.of(key)
                want = np.asarray(boundary.memory[key], np.uint8)[layout.address[rows]]
                differs = np.unique(layout.address[rows][got[rows] != want])
                diverged[key] = np.union1d(diverged.get(key, ()), _differing(layout, rows, got))
                if n:
                    stale.setdefault(key, np.zeros(size, bool))[differs] = True
                else:
                    report.add("start", key, differs, boundary.label)
    finally:
        _ctypes.dlclose(lib._handle)
    _placement(program, layout, report, diverged)
    _omissions(program, layout, trace, report, stale)
    return report

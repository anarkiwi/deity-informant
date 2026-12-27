"""6502/6510 machine code as C: a static whole-program lift, MLIR, then DREAM (``docs/cgen.md``).

:func:`translate` gives a ``.c`` of the code alone and a ``.h`` of the data regions, so programs
that differ only in their data or their origin give the same ``.c``.
"""

from __future__ import annotations

import collections
import copy
import itertools
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Callable

import numpy as np
from awhbitahl import facts as certified
from awhbitahl import synth
from awhbitahl.provenance import gather
from awhbitahl.trace import Facts
from cloudchaymber import frontier, masks, ranges
from cloudchaymber.flow.graph import STOPS, Graph
from cloudchaymber.flow.lattice import MustSet
from cloudchaymber.flow.solve import solve
from cloudchaymber.isa import MODE_LEN, OPCODES
from darc_cyty import extents as table_extents
from darc_cyty.cells import cells as decide_cells
from pycparser import c_ast

from .. import underlay, wholeprog

from . import cnodes as cn, cost, emit, lookaside, mlir, packing, playloop, printer
from . import constructs, folds, infojson, rows as table_rows, structure, traps as trapinfo, units
from .infojson import info_json
from .enums import Enums
from .layout import Layout, Names
from .cnodes import hexes
from .regions import Memory, background, code_bytes, pointer_pairs

__all__ = ["Program", "info_json", "jump_facts", "lift", "render", "translate"]

PROLOGUE = """#include <stdint.h>
#include "{header}"

uint8_t io_read(uint16_t a);
void io_write(uint16_t a, uint8_t v);
__attribute__((noreturn, leaf)) void trap(uint16_t k);
"""
_JMP, _JSR = 0x4C, 0x20
#: Opcodes leaving through a computed target: ``JMP (ind)``, ``RTS``, ``RTI``, ``BRK``, the JAMs.
_EXIT = STOPS - {_JMP}
#: Trap code of a read outside every array the program holds (not a ``CGEN_TRAPS`` index).
OOB_TRAP = 0xFFFF
#: The access helpers whose runtime traps ``OOB_TRAP`` on a byte it cannot keep exact.
OOB_HELPERS = frozenset({"rd", "oob_rd", "wr", "oob_wr"})
#: A helper a host may replace by linking its own.
WEAK = "__attribute__((weak)) "
#: ``oob_rd``: where the ``.h``'s ``CGEN_OOB_EXACT`` holds the byte the 6502 reads there
#: (``cgen_rd``), else a trap (``OOB_TRAP``).
OOB_RD = (
    WEAK + "uint8_t oob_rd(uint16_t a) {{ if (CGEN_OOB_EXACT) return cgen_rd(a); "
    "trap(0x{:04X}); }}"
).format(OOB_TRAP)

#: The ``.h``'s element of array ``a`` at a 16-bit offset ``b`` plus a byte index ``y``, modulo
#: 2^16 as the 6502's ``(zp),Y`` wraps: with 16-bit pointers the array's place at ``b``
#: indexed by ``y``, which the compiler can make a ``(zp),Y``.
IX = """#if UINTPTR_MAX == 0xFFFF
#define CGEN_IX(a, b, y) ((a) + (uint16_t)(b))[y]
#else
#define CGEN_IX(a, b, y) (a)[(uint16_t)((uint16_t)(b) + (y))]
#endif"""


def _hw_defines(named):
    """The ``#define`` of each register name of ``named`` (``devices.Named`` by name): a
    group's as a macro of its item."""
    out = []
    for name, r in sorted(named.items()):
        if r.index is None:
            out.append(f"#define {name} 0x{r.base:04X}")
        else:
            out.append(f"#define {name}(k) (0x{r.base:04X} + {r.stride} * (k))")
    return "\n".join(out)


def jump_facts(facts, image):
    """The computed-jump edges of ``facts``: those leaving an exit (``JMP (ind)``, ``RTS``,
    ``RTI``, ``BRK``) and those of ``JMP``/``JSR`` going elsewhere than their operand, as
    ``Facts``."""
    f = facts if isinstance(facts, Facts) else Facts.from_dict(facts)
    edges = {
        (src, dst)
        for src, dst in f.edges
        if image[src] in _EXIT
        or image[src] in (_JMP, _JSR)
        and dst != image[(src + 1) & 0xFFFF] | image[(src + 2) & 0xFFFF] << 8
    }
    return Facts(edges=sorted(edges))


def run_evidence(facts, given, paths):
    """The jump facts ``facts`` (or None) with what the run facts show of the code itself: the
    opcodes the runs of ``paths`` fetch at an instruction they store over (``writes``), and
    the stack heights the runs of ``given`` execute each at (``heights``)."""
    return Facts(
        edges=[] if facts is None else facts.edges,
        writes={a: v for a, v in (paths.fetches or {}).items() if a in paths.executed},
        heights=getattr(given, "heights", None) or {},
    )


def _slices(mem, used):
    """Per region, the held span it is a slice of (none unless ``used`` holds the code)."""
    return [mem.holding(org, org + n - 1) if "CODE" in used else None for org, n in mem.regions]


def _header(mem, used, traps, konsts, store, regions=None):
    """The ``.h``: origins, lengths and initial bytes of the regions (bytes only of those the
    ``.c`` uses, ``regions``, where given; those inside a held span are its slices), of the
    blocks (laid out as ``mem.packs`` gives, :mod:`.packing`) and of the held spans when
    ``used``, the constant bytes ``konsts`` the ``.c`` reads by name and the arrays' ``store``."""
    packs = mem.packs
    out, slices = ["#ifndef CGEN_DATA_H", "#define CGEN_DATA_H", "#include <stdint.h>"], _slices(
        mem, used
    )
    for k, (org, n) in enumerate(mem.regions):
        out += [f"#define R{k}_ORG 0x{org:04X}", f"#define R{k}_LEN {n}"]
        if slices[k] is None and _block(mem, org, org + n) is None and k in (regions or {k}):
            out.append(f"#define R{k}_INIT {hexes(mem.init[org : org + n])}")
    for b in sorted(mem.blocks_used):
        init = mem.block_init(b)
        out += packing.block_h(
            b, mem.blocks[b], packs.get(b), init, b in mem.direct, b in mem.searched
        )
    if "CODE" in used or "CODE_ORG" in used:
        out.append(f"#define CODE_ORG 0x{mem.code_span[0]:04X}")
    for j, (lo, hi) in enumerate(mem.held if "CODE" in used else ()):
        out += [f"#define C{j}_ORG 0x{lo:04X}", f"#define C{j}_LEN {hi - lo}"]
        if _block(mem, lo, hi) is None:
            out.append(f"#define C{j}_INIT {hexes(mem.init[lo:hi])}")
        if j in slices:
            # Past the span's last constant byte every byte is data: the bits stop there.
            top = lo + int(np.flatnonzero(mem.constant[lo:hi]).max(initial=-1)) + 1
            bits = np.packbits(mem.owner[lo : max(top, lo + 1)] >= 0, bitorder="little")
            out += [f"#define C{j}_BITS {top - lo}", f"#define C{j}_DATA_INIT {hexes(bits)}"]
    if "IMG_ORG" in used:
        out.append(f"#define IMG_ORG 0x{mem.loaded[0]:04X}")
    out += [f"#define {k} 0x{v:02X}" for k, v in sorted(konsts.items())]
    out.append(f"#define CGEN_TRAPS {hexes(traps, 4)}")
    return "\n".join([*out, *store, "#endif"]) + "\n"


def _inside(r):
    return f"(uint16_t)(a - {r}_ORG) < {r}_LEN"


def _data(j):
    off = f"(uint16_t)(a - C{j}_ORG)"
    return f"({off} >= C{j}_BITS || C{j}_DATA[{off} >> 3] >> ({off} & 7) & 1)"


def _var(cases, ext=False):
    """``cgen_var``: the promoted cell at ``a``, by the ``cases`` (``[(offset, lvalue)]``, the
    offset from ``CODE_ORG``), else a null pointer; ``cgen_var_at`` tests their range first."""
    lo, hi = cases[0][0], cases[-1][0]
    return [
        "static __attribute__((noinline)) uint8_t *cgen_var(uint16_t a) {",
        "switch ((uint16_t)(a - CODE_ORG)) {",
        *(f"case 0x{d:X}: return &{ref};" for d, ref in cases),
        "}",
        "return 0;",
        "}",
        f"{'' if ext else 'static inline '}uint8_t *cgen_var_at(uint16_t a) {{",
        f"return (uint16_t)(a - (CODE_ORG + 0x{lo:X})) <= 0x{hi - lo:X} ? cgen_var(a) : 0;",
        "}",
    ]


#: A reader's test for a promoted cell at ``a`` (``cgen_var``), and a writer's.
VAR_RD = ["uint8_t *c = cgen_var_at(a);", "if (c) return *c;"]
VAR_WR = ["uint8_t *c = cgen_var_at(a);", "if (c) {", "*c = v;", "return;", "}"]


def _runs(t):
    """The tables of the runs ``CGEN_t_*``."""
    return [f"static const uint16_t {t}_{k}[] = {{CGEN_{t}_{k}}};" for k in ("ORG", "LEN")]


#: The tables of a byte no array holds: the program's runs (``CGEN_PROG_*``) and the
#: background table (``CGEN_BG*``).
UNHELD = [
    *_runs("PROG"),
    *(f"static const uint16_t BG_{k}[] = {{CGEN_BG_{k}}};" for k in ("ORG", "AT", "M")),
    "static const uint8_t BG[] = {CGEN_BG_INIT};",
]
#: ``cgen_ram``: the byte at ``a`` of the bytes no array holds a store may write
#: (``CGEN_RAM_*``: their runs, each run's offset into ``RAM`` and the entry bytes), else a
#: null pointer.
RAM = [
    "static uint8_t *cgen_ram(uint16_t a) {",
    *_runs("RAM"),
    "static const uint16_t RAM_AT[] = {CGEN_RAM_AT};",
    "static uint8_t RAM[CGEN_RAM_N] = {CGEN_RAM_INIT};",
    "for (uint8_t i = 0; i < sizeof RAM_ORG / sizeof *RAM_ORG; ++i) {",
    "uint16_t o = a - RAM_ORG[i];",
    "if (o < RAM_LEN[i])",
    "return RAM + RAM_AT[i] + o;",
    "}",
    "return 0;",
    "}",
]


def _within(t):
    """A test of ``a`` in one of the runs ``t`` (``t_ORG``, ``t_LEN``)."""
    return [
        f"for (uint16_t i = 0; i < sizeof {t}_ORG / sizeof *{t}_ORG; ++i) {{",
        f"if ((uint16_t)(a - {t}_ORG[i]) < {t}_LEN[i])",
    ]


def _unheld(ram):
    """``cgen_unheld``: the byte read at ``a`` where no array holds it: a byte of the program
    traps (``OOB_TRAP``), one a store may write (where the conditions ``ram`` hold) reads
    ``cgen_ram``, any other the machine's entry byte, its run's in the background table."""
    out = ["static uint8_t cgen_unheld(uint16_t a) {", *_within("PROG"), f"trap(0x{OOB_TRAP:04X});"]
    out.append("}")
    out += ["uint8_t *r = cgen_ram(a);", "if (r)", "return *r;"] if ram else []
    return out + [
        "uint16_t i = sizeof BG_ORG / sizeof *BG_ORG - 1;",
        "while (a < BG_ORG[i])",
        "--i;",
        "return BG[(uint16_t)(BG_AT[i] + (a & BG_M[i]))];",
        "}",
    ]


def _unheld_wr(spans):
    """``cgen_unheld_wr``: the write of ``v`` at ``a`` where no region holds it, exact as
    :func:`_unheld` reads it back or a trap (``OOB_TRAP``): a byte a store may write
    (``cgen_ram``) takes it; a constant byte of a held span ``spans`` or of the program, or
    one outside every store's addresses, keeps its value or traps."""
    out = ["static __attribute__((noinline)) void cgen_unheld_wr(uint16_t a, uint8_t v) {"]
    for j in spans:
        out += [f"if ({_inside(f'C{j}')}) {{", f"if (C{j}[a - C{j}_ORG] != v)"]
        out += [f"trap(0x{OOB_TRAP:04X});", "return;", "}"]
    out += ["uint8_t *r = cgen_ram(a);", "if (r) {", "*r = v;", "return;", "}"]
    return out + ["if (cgen_unheld(a) != v)", f"trap(0x{OOB_TRAP:04X});", "}"]


def _rd(regions, vol, spans, var=False, below=False):
    """``cgen_rd``: the byte the 6502 reads at ``a``, by the promoted cells (with ``var``), the
    volatile condition ``vol``, the origins and lengths of ``regions`` and the held ``spans``,
    then where the program holds none :func:`_unheld`; ``below`` (RAM lies below the devices:
    the access is of the device there) tests ``vol`` first."""
    arrays = [*regions, *(f"C{j}" for j in spans)]
    out = ["static __attribute__((noinline)) uint8_t cgen_rd(uint16_t a) {"]
    found = [VAR_RD if var else [], [f"if ({vol}) return io_read(a);"] if vol else []]
    out += sum(reversed(found) if below else found, [])
    if not arrays:
        return out + ["return cgen_unheld(a);", "}"]
    tables = ["static uint8_t *const OOB_AT[] = {CGEN_ARRAYS};"] + [
        f"static const uint16_t OOB_{k}[] = {{CGEN_ARRAYS_{k}}};" for k in ("ORG", "LEN")
    ]
    return (
        tables
        + out
        + [
            "for (uint8_t i = 0; i < sizeof OOB_ORG / sizeof *OOB_ORG; ++i) {",
            "uint16_t o = a - OOB_ORG[i];",
            "if (o < OOB_LEN[i]) return OOB_AT[i][o];",
            "}",
            "return cgen_unheld(a);",
            "}",
        ]
    )


def _unheld_h(mem, used, cases, program, ram=None):
    """The ``.h``'s tables of :func:`_unheld` over the bytes ``cgen_rd`` finds in no array
    (none in a region, a held span when ``used`` holds the code, or a promoted cell of
    ``cases``) outside the volatile ranges: those of ``loaded`` and the ``program`` mask
    (init's stores) as runs ``CGEN_PROG_*`` (joined across the held bytes), unless ``ram`` is
    None the others a store may write (the ``ram`` mask, every byte when True) as runs
    ``CGEN_RAM_*`` (joined across the held and the program's, each run's offset ``_AT`` into
    the entry bytes ``_INIT``, ``_N`` of them), the machine's entry bytes (``Memory.image``)
    of the rest as :func:`regions.background`'s table."""
    held = (mem.owner >= 0) | mem.vol
    masks.mask(
        mem.held if "CODE" in used else (),
        at=[(mem.code_span[0] + d) & 0xFFFF for d, _ in cases],
        out=held,
    )
    prog = program.copy()
    prog[mem.loaded[0] : mem.loaded[1]] = True
    prog &= ~held
    out, kinds = [], [("PROG", prog, held)]
    rest = ~prog & ~held
    if ram is not None:
        kinds.append(("RAM", rest & ram, np.zeros_like(held)))
    for name, mask, join in kinds:
        runs = []
        for o, n in masks.runs(mask | join):
            t = np.flatnonzero(mask[o : o + n])
            if t.size:
                runs.append((o + int(t[0]), int(t[-1] - t[0]) + 1))
        # A run of every byte is two: a length is 16 bits.
        runs = [(0, 0xFFFF), (0xFFFF, 1)] if runs == [(0, 0x10000)] else runs
        out += [
            f"#define CGEN_{name}_ORG {hexes((o for o, _ in runs), 4) or '0'}",
            f"#define CGEN_{name}_LEN {hexes((n for _, n in runs), 0) or '0'}",
        ]
        if name == "RAM":
            at = np.cumsum([0] + [n for _, n in runs])
            data = b"".join(bytes(mem.image[o : o + n]) for o, n in runs)
            out += [
                f"#define CGEN_RAM_AT {hexes(at[:-1], 0) or '0'}",
                f"#define CGEN_RAM_N {max(len(data), 1)}",
                f"#define CGEN_RAM_INIT {hexes(data) or '0'}",
            ]
            rest &= ~mask
    entries, pool = background(mem.image, rest)
    out += [
        f"#define CGEN_BG_{k} {hexes((e[i] for e in entries), 0)}"
        for i, k in enumerate(("ORG", "AT", "M"))
    ]
    return out + [f"#define CGEN_BG_INIT {hexes(pool)}"]


def _wr(vol, var=False, ext=False, below=False):
    """``wr``: a write dispatcher over the promoted cells (with ``var``), the regions
    (``CGEN_REGIONS``, slices of held spans included: those are the spans' data bytes) and the
    volatile condition ``vol`` (first where ``below``, as :func:`_rd`), then the host's
    ``oob_wr`` (``CGEN_OOB``) or :func:`_unheld_wr`."""
    out = ["static uint8_t *const WR_AT[] = {CGEN_REGIONS};"] + [
        f"static const uint16_t WR_{k}[] = {{CGEN_REGIONS_{k}}};" for k in ("ORG", "LEN")
    ]
    out += [
        f"{'' if ext else 'static '}__attribute__((noinline)) void wr(uint16_t a, uint8_t v) {{"
    ]
    device = [f"if ({vol}) {{ io_write(a, v); return; }}"] if vol else []
    out += device if below else []
    out += VAR_WR if var else []
    out += [
        "for (uint8_t i = 0; i < sizeof WR_ORG / sizeof *WR_ORG; ++i) {",
        "uint16_t o = a - WR_ORG[i];",
        "if (o < WR_LEN[i]) {",
        "WR_AT[i][o] = v;",
        "return;",
        "}",
        "}",
    ]
    out += [] if below else device
    return out + ["cgen_unheld_wr(a, v);", "}"]


def _block(mem, lo, hi):
    """The block array the ``.c`` uses holding ``[lo, hi)``, else None."""
    b = mem.block_of(lo, hi - 1)
    return b if b in mem.blocks_used else None


#: The type of an array the ``.c`` indexes from a place far below its start (:func:`_displaced`):
#: llvm-mos reduces that place to a byte where it has put the array in zero page, so the array
#: names its section.
DATA = '__attribute__((section(".data"))) uint8_t'
#: How far below its start an array in zero page may be indexed from: llvm-mos places its 32
#: imaginary registers there below any.
ZP_SLACK = 32


def _displaced(mem, mod, fns):
    """The arrays (``Rk``, ``Cj``) the functions ``fns`` or a span's reader index, themselves or
    through a view, from a place more than :data:`ZP_SLACK` below their start."""
    views = {name: k for name, k, _ in mod.dobjs.values()}
    slices = _slices(mem, mod.uses.symbols)
    out = {f"C{j}" for j in mod.uses.checked}
    for name in cn.displaced(fns, ZP_SLACK):
        k = views.get(name, name)
        out.add(k if isinstance(k, str) else f"C{k[1]}" if isinstance(k, tuple) else f"R{k}")
    return out | {f"C{j}" for k, j in enumerate(slices) if j is not None and f"R{k}" in out}


def _type(mem, name):
    """The type array ``name`` is defined with."""
    return DATA if name in mem.displaced else "uint8_t"


def _storage(mem, used, helpers, regions, placed=None):
    """The ``.h``'s arrays, laid out by where the state puts its data: ``CGEN_STORAGE`` (the
    ``.c`` defines them by it) holds the held spans, the ``regions`` not inside one and the
    spans' data bits; a region inside a span is its slice; ``rd`` and ``wr`` find them by
    the ``CGEN_ARRAYS`` and ``CGEN_REGIONS`` lists; ``CGEN_EXTERN`` declares them (a block
    laid out as ``mem.packs`` gives); where ``placed`` (:func:`placement`) is given, built
    with ``CGEN_PLACED`` they leave its blocks out, at their addresses."""
    packs = mem.packs
    spans = range(len(mem.held)) if "CODE" in used else range(0)
    blocks = sorted(mem.blocks_used)
    defs = [(DATA, f"B{b}", f"B{b}_LEN", f"B{b}_INIT") for b in blocks]
    out, slices = [], _slices(mem, used)
    for j in spans:
        b = _block(mem, *mem.held[j])
        if b is None:
            defs.append((_type(mem, f"C{j}"), f"C{j}", f"C{j}_LEN", f"C{j}_INIT"))
        else:
            out.append(packing.view(b, packs.get(b), f"C{j}", mem.held[j][0]))
    for k in regions:
        j, (org, n) = slices[k], mem.regions[k]
        b = _block(mem, org, org + n)
        if j is not None and packs.get(b) is None:
            out.append(f"#define R{k} (C{j} + (R{k}_ORG - C{j}_ORG))")
        elif b is not None:
            out.append(packing.view(b, packs.get(b), f"R{k}", org))
        else:
            defs.append((_type(mem, f"R{k}"), f"R{k}", f"R{k}_LEN", f"R{k}_INIT"))
    for j in spans if "codechk" in helpers else ():
        if j in slices:
            defs.append(("const uint8_t", f"C{j}_DATA", "", f"C{j}_DATA_INIT"))
    out += _defined(defs, None if placed is None else {f"B{b}" for b in placed})
    whole = [f"R{k}" for k in regions if slices[k] is None]
    for name, arrays in (
        ("ARRAYS", [*whole, *(f"C{j}" for j in spans)]),
        ("REGIONS", [f"R{k}" for k in regions]),
    ):
        out.append(f"#define CGEN_{name} {', '.join(arrays)}")
        out += [
            f"#define CGEN_{name}_{x} {', '.join(f'{a}_{x}' for a in arrays)}"
            for x in ("ORG", "LEN")
        ]
    return out


def _defined(defs, placed=None):
    """``CGEN_STORAGE`` and ``CGEN_EXTERN`` of the arrays ``defs``; with ``placed`` names,
    those left out where ``CGEN_PLACED`` is defined."""

    def lines(ds):
        return [
            f"#define CGEN_STORAGE {' '.join(f'{t} {n}[{d}] = {{{i}}};' for t, n, d, i in ds)}",
            f"#define CGEN_EXTERN {' '.join(f'extern {t} {n}[{d}];' for t, n, d, _ in ds)}",
        ]

    if placed is None:
        return lines(defs)
    kept = [d for d in defs if d[1] not in placed]
    return ["#ifdef CGEN_PLACED", *lines(kept), "#else", *lines(defs), "#endif"]


def _array(k):
    """The array of region ``k`` or held span ``("held", j)``."""
    return f"C{k[1]}" if isinstance(k, tuple) else f"R{k}"


def _objects_h(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    mem, dobjs, packs, extents, acc=None, written=(), proven=None
):
    """The ``.h`` lines of the data objects ``dobjs`` (``{base: (name, region, pcs)}``):
    each one's origin, length and place, in its block as ``packs`` lays it out, its length
    its ``proven`` extent's, else the state's run's (``acc``) if given; a pointer to constant
    bytes but for those ``written`` names."""
    proven = proven or {}
    out = []
    for base, (name, k, pcs) in dobjs.items():
        org, n = printer.span_of(mem, k)
        b = _block(mem, org, org + n)
        typed = packing.WRITTEN if name in written else packing.CONST
        out.append(f"#define {name}_ORG 0x{base:04X}")
        if b in packs:
            ext = extents.get(base)
            size = proven.get(base, 0 if ext is None else ext[1] - base)
            out.append(f"#define {name}_LEN {size}")
            out.append(packing.view(b, packs[b], name, base, typed))
            continue
        ext = None if acc is None else packing.extent((org, org + n), base, pcs, acc)
        size = org + n - base if acc is None else (0 if ext is None else ext[1] - base)
        size = proven.get(base, size)
        out.append(f"#define {name}_LEN {size}")
        arr = _array(k)
        at = f"{arr} + ({name}_ORG - {arr}_ORG)"
        out.append(f"#define {name} {packing.typed_view(at, typed)}")
    return out


def _rows_h(mem, mod):
    """The ``.h`` lines of the rows the ``.c`` reads (:mod:`rows`): each one's struct, and of
    those at a byte offset the accessor from where their first byte lies. The array may end
    inside the last row, after the last field read there: where pointers are wider than the
    program's the row's address is computed as a number, so that no compiler takes the whole
    row to be in the array."""
    out, near, far = [], [], []
    for name, row in mod.row_names.items():
        org, n = printer.span_of(mem, row.place)
        b = _block(mem, org, org + n)
        if b in mem.packs:
            at = packing.position(b, mem.packs[b], row.base)
        else:
            at = f"{_array(row.place)} + {row.base - org}"
        out.append(table_rows.struct(name, row.stride))
        near.append(f"#define {name}(at) ((struct {name} *)({at} + (at)))")
        far.append(f"#define {name}(at) ((struct {name} *)((uintptr_t)({at}) + (at)))")
    if out:
        out += ["#if UINTPTR_MAX == 0xFFFF", *near, "#else", *far, "#endif"]
    return out + [table_rows.struct(f"{o}_row", n) for o, n in sorted(mod.row_widths.items())]


def _overrun_h(dobjs, lengths, ends):
    """``<name>_OVERRUN``: per table object with overrun entries (its length past its
    ordinary entries', :attr:`printer.Module.ext_end`), its first overrun entry."""
    return [
        f"#define {name}_OVERRUN 0x{ends[base]:02X}"
        for base, (name, _, _) in dobjs.items()
        if base in ends and lengths.get(base, 0) > ends[base]
    ]


def _span_end(mem, k):
    """``(origin, end)`` of region ``k`` or held span ``("held", j)``."""
    org, n = printer.span_of(mem, k)
    return org, org + n


def _check_sited(mod, unsited):
    """Raises ``ValueError`` where the ``.c`` names an array of a block its header keeps only as
    far as its recorded sites reach (:func:`_packs`) at an access that is none of them
    (``unsited``)."""
    blocks = [mod.mem.blocks[b] for b in mod.mem.blocks_used]
    held = {x for x, (o, _) in _arrays(mod.mem).items() if any(a <= o < z for a, z in blocks)}
    lost = sorted((mod.view_pcs.keys() - mod.whole_views) & unsited & held)
    if lost:
        raise ValueError(f"arrays read at no recorded site: {', '.join(lost)}")


def _arrays(mem):
    """``{name: (origin, length)}`` of the regions (``Rk``) and held spans (``Cj``)."""
    out = {f"R{k}": (o, n) for k, (o, n) in enumerate(mem.regions)}
    return out | {f"C{j}": (a, z - a) for j, (a, z) in enumerate(mem.held)}


def _pointer_reads(p):
    """``{(pc, False): addresses}``: the pointer bytes the jumps the proven runs took read, by
    the lift's address sets; the facts record no read of them."""
    return {
        k: {a for x, y in runs for a in range(x, y)}
        for k, runs in (p.addr_sets or {}).items()
        if not k[1] and k not in p.proof.accesses and p.proof.ran(k[0])
    }


def _unplaced(mod, proof, read):
    """The arrays the ``.c`` names at a site the proven runs took that neither they nor ``read``
    (:func:`_pointer_reads`) place the accesses of: a header must keep them whole."""
    at = {q for q, _ in proof.accesses.keys() | read.keys()}
    return {
        x
        for x, pcs in mod.view_pcs.items()
        if any(q not in at and proof.ran(q) for q in pcs - {None})
    }


def _fixed(mod, pcs, acc):
    """The addresses of the sites ``pcs`` that no run of one state (``acc``) takes and the runs
    of the others take at one address: the ``.c`` names it in every state."""
    keys = {(q, s) for q in pcs - {None} for s in (False, True)} - acc.keys()
    taken = [mod.proof.accesses.get(key, ()) for key in keys]
    return {a for at in taken if len(at) == 1 for a in at}


def _row_views(mem, mod, b, views, objs, acc):
    """The ``(origin, length)`` of each row in block ``b`` some field of which the state's
    ``views`` or the runs of its objects ``objs`` take a byte of: every byte from the row's
    first, unread ones too, so that the row's fields lie as far apart as the code has them."""
    out = []
    for row in mod.row_names.values():
        org, n = printer.span_of(mem, row.place)
        if _block(mem, org, org + n) != b:
            continue
        starts = set(row.arrays.values())
        runs = [packing.extent(mem.blocks[b], o, objs[o], acc) for o in starts & objs.keys()]
        ends = [o + n for o, n in views if o in starts] + [run[1] for run in runs if run]
        if max(ends, default=0) > row.base:
            out.append((row.base, max(ends) - row.base))
    return out


def _packs(mem, mod, text, acc):
    """``(packs, extents)``: per block the runs of one state's layout (:func:`packing.parts`;
    its accesses ``acc``, the ``.c`` ``text``), and per object base its extent: an array the
    ``.c`` names only by its sites' offsets is an object from its origin, any other whole; one
    a site of no instruction (operations the lift fused, whose reads no fact places) names
    also from its origin to the last byte such a site may reach (``view_ends``); one holding a
    site's own operand (``view_operands``), which no access records, also to that operand; one
    a site no run of the state takes names at one address (:func:`_fixed`), to that byte. The
    rows the ``.c`` reads are each one view, from their first byte to the last of any field."""
    names, packs, extents = packing.named(text), {}, {}
    arrays = [(x, o, n) for x, (o, n) in _arrays(mem).items()]
    for b in sorted(mem.blocks_used):
        lo, hi = mem.blocks[b]
        views = [
            (o, n)
            for x, o, n in arrays
            if x in names and (x in mod.whole_views or x not in mod.view_pcs)
        ]
        objs = {
            base: pcs - {None}
            for base, (_, k, pcs) in mod.dobjs.items()
            if _block(mem, *_span_end(mem, k)) == b or lo <= base < hi
        }
        for x, o, n in arrays:
            if x in names and x in mod.view_pcs and x not in mod.whole_views and lo <= o < hi:
                objs[o] = set(objs.get(o, ())) | mod.view_pcs[x] - {None}
                views += [
                    (o, q + 1 - o) for q in _fixed(mod, mod.view_pcs[x], acc) if o <= q < o + n
                ]
        starts = {x: (o, o + n) for x, o, n in arrays}
        starts |= {x: (o, _span_end(mem, k)[1]) for o, (x, k, _) in mod.dobjs.items()}
        for x, own in mod.view_operands.items():
            o, end = starts[x]
            if lo <= o < hi:
                views += [(o, q + 1 - o) for q in own if o <= q < end]
        views += [
            (o, n)
            for o, n in mod.ext_len.items()
            if lo <= o < hi and any(o <= a < o + n for at in acc.values() for a in at)
        ]
        for x, end in mod.view_ends.items():
            o = starts[x][0]
            if lo <= o < hi:
                views.append((o, min(end + 1, hi) - o))
        for j, span in enumerate(mod.block_objects(b)[0]):
            ext = packing.hull(span, mod.object_sites(b, j), acc)
            extents[("obj", b, j)] = ext
            views += [(ext[0], ext[1] - ext[0])] if ext else []
        views += _row_views(mem, mod, b, views, objs, acc)
        packs[b], ext = packing.parts((lo, hi), views, objs, acc)
        extents.update(ext)
    return packs, extents


def _object_extent(mod, packs, extents, key):
    """``[lo, hi)`` of block object ``key`` in one state's layout (its extent in ``extents``)
    where ``packs`` lays its block out, else whole."""
    b, j = key
    span = mod.block_objects(b)[0][j]
    return extents.get(("obj", *key)) or (span[:2] if b not in packs else (span[0], span[0]))


def _object_place(mem, mod, packs, extents, key):
    """``(origin, position)`` of block object (or table) ``key`` in one state's layout: its
    origin and where it lies in its block."""
    b = key[0]
    lo = _object_extent(mod, packs, extents, key)[0]
    if b not in packs:
        return lo, lo - mem.blocks[b][0]
    pos = packing.place(packs[b], lo)
    return lo, 0 if pos is None else pos


def placement(mem, mod, packs, extents):
    """Per data block whose objects the ``.c`` reads, where it loads so that the object with
    the most read sites lies at its origin: ``{b: {"addr", "object", "unfolded"}}``, the
    other objects' origins less where they then lie (``unfolded``). Raises ``ValueError``
    where the block would not fit the address space."""
    out = {}
    for b in sorted(mem.blocks_used):
        keys = sorted(k for k in mod.uses.objects if k[0] == b and len(k) == 2)
        if not keys:
            continue
        sites = collections.Counter(mod.block_objects(b)[1].values())
        best = max((sites[k[1]], -k[1], k) for k in keys)[2]
        lo, pos = _object_place(mem, mod, packs, extents, best)
        runs = packs.get(b)
        size = mem.blocks[b][1] - mem.blocks[b][0] if runs is None else sum(z - a for a, z in runs)
        addr = lo - pos
        if addr < 0 or addr + size > 0x10000:
            raise ValueError(f"block {b} placed at its object's origin wraps: ${addr:X}+{size}")
        unfolded = {}
        for key in sorted(k for k in mod.uses.objects if k[0] == b and k != best):
            org, at = _object_place(mem, mod, packs, extents, key)
            unfolded["O" + "_".join(map(str, key))] = org - (addr + at)
        name = "O" + "_".join(map(str, best))
        out[b] = {"addr": addr, "object": name, "unfolded": unfolded}
    return out


def placed_h(placed, objects):
    """The ``.h`` lines of the blocks ``placed`` puts at addresses (:func:`placement`) and
    the reads ``Ob_j_AT(X, K)`` of the block ``objects`` (keys): built with ``CGEN_PLACED``,
    each block at its address and each object read at ``X + K`` less its ``unfolded``
    offset (none for the one at its origin); else in the block array, as without
    ``placed``."""
    out = ["#ifdef CGEN_PLACED"]
    left = {n: r for at in placed.values() for n, r in [(at["object"], 0), *at["unfolded"].items()]}
    names = ["O" + "_".join(map(str, k)) for k in sorted(objects)]

    def view(n):
        return f"#define {n}_AT(X, K) ({n}[(uint16_t)((X) + (K) - {n}_ORG)])"

    out += [f"#define B{b} ((uint8_t *)B{b}_ADDR)" for b in sorted(placed)]
    for n in names:
        r = left[n]
        k = "K" if r == 0 else f"(K) {'-' if r > 0 else '+'} {abs(r)}"
        out.append(f"#define {n}_AT(X, K) (((uint8_t *)(uintptr_t)(uint16_t)(X))[{k}])")
    out += ["#else", *(view(n) for n in names), "#endif"]
    return [f"#define B{b}_ADDR 0x{at['addr']:04X}" for b, at in sorted(placed.items())] + out


def _block_objects_h(mem, mod, packs, extents):
    """The ``.h`` lines of the objects of the data blocks the ``.c`` reads
    (:meth:`printer.Module.block_objects`): each one's length, origin and place in its block, as
    one state lays it out (its extent in ``extents``) where ``packs`` does, else whole. Where
    pointers are 16-bit the place is less the origin, so a read adds one constant."""
    out, near, far = [], [], []
    for key in sorted(k for k in mod.uses.objects if k[0] in mem.blocks_used):
        b, name = key[0], "O" + "_".join(map(str, key))
        lo, hi = _object_extent(mod, packs, extents, key)
        out.append(f"#define {name}_LEN {hi - lo}")
        view = packing.view(b, packs.get(b), name, lo, packing.CONST)
        far += [f"#define {name}_ORG 0x{lo:04X}", view]
        at = view.removeprefix(f"#define {name} ").replace(f"{name}_ORG", f"0x{lo:04X}")
        near += [
            f"#define {name}_ORG 0",
            f"#define {name} (({packing.CONST} *)((uintptr_t){at} - 0x{lo:04X}))",
        ]
    if not out:
        return []
    return [*out, "#if UINTPTR_MAX == 0xFFFF", *near, "#else", *far, "#endif"]


def _dispatch(
    mem, helpers, used, cases, program, ram, ext=False
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """``(c lines, h lines)``: ``oob_rd`` (unless the host's) and ``wr`` over the regions
    outside the held spans, the volatile ranges and the held spans (whose data bytes ``Cj_DATA``
    marks), ``wr`` then :func:`_unheld_wr` (unless the host's ``oob_wr``, which ``wr`` then
    calls), ``oob_wr`` (unless the host's) ``wr``; ``rd``, ``oob_rd`` for a load the lift
    places nowhere; ``io_touch``, a read whose value nothing uses, made in the volatile
    ranges only; and ``codechk``: whether a held constant byte would change. ``cgen_rd``
    and ``oob_wr`` find the promoted cells ``cases`` (``cgen_var``) first, as ``wr`` does
    where an access needs it, and the bytes in no array by :func:`_unheld_h` (``program``
    init's stores, ``ram`` the bytes a store may write, every one when True); ``ext``: the
    helpers other units call external."""
    out, h, link = [], [], "" if ext else "static "
    vol = " || ".join(
        f"(a >= 0x{lo:04X} && a < 0x{hi:04X})" if hi < 0x10000 else f"a >= 0x{lo:04X}"
        for lo, hi in mem.volatile
    )
    below = bool((mem.io & ~mem.vol).any())
    spans = range(len(mem.held)) if "CODE" in used else range(0)
    slices = _slices(mem, used)
    sliced = [j for j in spans if j in slices]
    regions = [f"R{k}" for k, j in enumerate(slices) if j is None]
    writes = bool(helpers & {"wr", "oob_wr"})
    reads = bool(helpers & {"rd", "oob_rd"})
    var = bool(cases) and bool(helpers & {"cgen_var", "rd", "oob_rd", "oob_wr"})
    if var:
        used.add("CODE_ORG")
        out += _var(cases, ext)
    if reads or writes:
        program = np.zeros(0x10000, dtype=bool) if program is None else program
        h = _unheld_h(mem, used, cases if var else (), program, ram if writes else None)
        out += UNHELD + (RAM if writes else []) + _unheld(writes)
    if reads:
        out += _rd(regions, vol, spans, var, below)
    if "rd" in helpers:
        out.append(
            f"{'' if ext else 'static inline '}uint8_t rd(uint16_t a) {{ return cgen_rd(a); }}"
        )
    if "oob_rd" in helpers:
        out += [OOB_RD]
        h += ["#ifndef CGEN_OOB_EXACT", "#define CGEN_OOB_EXACT 0", "#endif"]
    if writes:
        out += _unheld_wr(spans) + _wr(vol, "cgen_var" in helpers, ext, below)
    if "oob_wr" in helpers:
        own = VAR_WR if var and "cgen_var" not in helpers else []
        out += [WEAK + "void oob_wr(uint16_t a, uint8_t v) {", *own, "wr(a, v);", "}"]
    if "io_touch" in helpers:
        out += [link + "__attribute__((noinline)) void io_touch(uint16_t a) {"]
        out += [f"if ({vol})", "(void)io_read(a);", "}"]
    if "codechk" in helpers:
        out += [link + "__attribute__((noinline)) uint8_t codechk(uint16_t a, uint8_t v) {"]
        for j in spans:
            nd = f" && !{_data(j)}" if j in sliced else ""
            out += [f"if ({_inside(f'C{j}')}) return C{j}[a - C{j}_ORG] != v{nd};"]
        out += ["(void)a;", "(void)v;", "return 0;", "}"]
    return out, h


def _checked_reader(j, var):
    """``rdCj``: held span ``j``'s bounds-checked reader of a base plus a byte, the promoted
    cells first with ``var``."""
    p, y, a, o = (cn.ident(x) for x in "pyao")
    org, n = cn.ident(f"C{j}_ORG"), cn.ident(f"C{j}_LEN")
    body = []
    if var:
        cell = cn.ident("c")
        body += [
            cn.decl("a", "uint16_t", cn.binop("+", p, y)),
            cn.decl("c", "uint8_t *", cn.call("cgen_var_at", a)),
            cn.when(cell, [cn.ret(c_ast.UnaryOp("*", cell))]),
        ]
    body += [
        cn.decl("o", "uint16_t", cn.binop("+", cn.binop("-", p, org), y)),
        cn.ret(
            c_ast.TernaryOp(
                cn.binop("<", o, n), cn.index(f"C{j}", o), cn.call("oob_rd", cn.binop("+", p, y))
            )
        ),
    ]
    params = [("p", "uint16_t"), ("y", "uint8_t")]
    head = cn.function(f"rdC{j}", "uint8_t", params, ("static",), ("noinline",))
    return cn.define(head, body)


def _tagged(node, rec):
    """``node`` printing marker record ``rec``."""
    cn.prov(node).rec = rec
    return node


def _init_c(name):
    """The prologue ``name``: the state's volatile writes and sensitive reads, in order, from
    the ``.h`` (``CGEN_IO_INIT``); the state's memory is the ``.h``'s data."""
    return [f"void {name}(void) {{", "CGEN_IO_INIT", "}"]


def _io_rows(st, k, sensitive):
    """``[(addr, value, write)]``: run ``k`` of init ``st``'s volatile writes and its reads
    of the ``sensitive`` addresses, in order."""
    keep = set(sensitive)
    return [(x, v, w) for x, v, w in st.io[k] if w or x in keep]


def _io_h(rows):
    """The ``.h``'s replayed volatile accesses ``rows`` ``[(addr, value, write)]`` of the
    state, in order."""
    out = [f"#define CGEN_IO_N {len(rows)}"]
    calls = [
        f"io_write(0x{x:04X}, 0x{v:02X});" if w else f"(void)io_read(0x{x:04X});"
        for x, v, w in rows
    ]
    out += [" \\\n  ".join(["#define CGEN_IO_INIT", *calls])]
    if rows:
        out += [
            f"#define CGEN_IO_AT {hexes((x for x, _, _ in rows), 4)}",
            f"#define CGEN_IO_VAL {hexes(v for _, v, _ in rows)}",
            f"#define CGEN_IO_W {', '.join(str(int(w)) for _, _, w in rows)}",
        ]
    return out


@dataclass
class Program:  # pylint: disable=too-many-instance-attributes
    """What :func:`render` prints: lifted functions (sorted by entry PC) and their machine."""

    funcs: list
    entries: list
    image: bytes
    starts: set
    volatile: list
    sensitive: tuple = ()
    loaded: tuple | None = None
    constant: frozenset | None = None
    jumps: dict | None = None
    sets: dict | None = None
    #: Per instruction start whose opcode is no constant byte, the opcodes lifted at it.
    opcodes: dict | None = None
    written: list = ()
    bounds: dict | None = None
    addr_sets: dict | None = None
    #: The accesses into the data block, ``{(pc, store): runs}`` (``Program.data``).
    data: dict | None = None
    #: Per ``(zp),Y`` access, the words its pointer may hold (``Program.ptr_sets``).
    ptr_sets: dict | None = None
    #: The instruction bytes of the code no run takes that no access takes
    #: (:func:`unrun_code`), with the facts.
    unrun: np.ndarray | None = None
    reach: dict | None = None
    proven: dict | None = None
    #: Per access of no one address its hull and its base's (``Program.bases``).
    bases: dict | None = None
    #: The song set's certified run facts the caller gave (:class:`awhbitahl.facts.Facts`).
    proof: certified.Facts | None = None
    #: The facts the code's paths take: :attr:`proof` joined with the synthetic facts
    #: (``awhbitahl.synth.join``), else :attr:`proof`.
    paths: certified.Facts | None = None
    #: The table extents the run facts prove (:func:`darc_cyty.extents.layout`), with them.
    extents: table_extents.Layout | None = None
    #: Per indexed instruction the code's index range (:func:`.ranges.index_ranges`), a
    #: check of the run facts.
    ranges: dict | None = None
    #: The seconds :func:`lift` spent by part: ``tables`` (the layout), ``synthetic`` (a
    #: callable giving the synthetic facts) and ``native`` (the native lifts, ``lifts`` of them).
    times: dict | None = None
    lifts: int = 0
    #: ``[(pc, copy)]`` run only as another copy of its class ran (``Program.class_run``).
    class_run: list = ()
    #: ``[(entries, rule, nodes)]``: every set of copies the fold considered (``Program.classes``).
    classes: list = ()
    #: The synthetic facts the paths join (``awhbitahl.synth.Synthesized``), if any.
    synthetic: object = None
    #: ``{(branch, target): why}`` of the branch sides the synthetic facts find unreachable
    #: (``awhbitahl.synth.Synthesized.sides``), lifted as no deopt.
    unreachable: dict | None = None
    regs: dict | None = None
    bounded: dict | None = None
    init: tuple | None = None
    #: The bytes init leaves constant for the other entries (*Init*), ascending.
    fixed: np.ndarray | None = None
    #: The stores of the entries' lift (``"entries"``: :func:`traps.stores`).
    stores: dict | None = None
    #: The bytes init stores in some state it leaves, or a code state differs in.
    init_stored: np.ndarray | None = None
    #: The register named at an address (``devices.Model.names``), or None: none named.
    names: Callable | None = None
    #: The ``[(lo, hi)]`` ranges (``hi`` exclusive) the caller reads between calls.
    live: tuple = ()
    #: How the program uses RAM below its devices (:class:`.underlay.Below`), None: it does not.
    below: object = None

    def unbounded(self):
        """``[(pc, "no set")]`` of the pointer accesses (``reach``) no address set bounds."""
        sets = {pc for pc, _ in self.addr_sets or {}} | {pc for pc, _ in self.data or {}}
        return [(pc, "no set") for pc in sorted(set(self.reach or {}) - sets)]


def _ranked(progs):
    """The functions of the lifts ``progs`` sorted by entry PC, their ``CALL`` s renumbered,
    and the index of the lift each comes from."""
    items = [(fn, k, i) for k, prog in enumerate(progs) for i, fn in enumerate(prog.functions)]
    order = sorted(range(len(items)), key=lambda j: items[j][0]["pc"])
    remap = {items[j][1:]: n for n, j in enumerate(order)}
    funcs, origin = [], []
    for j in order:
        fn, k, _ = items[j]
        for op in (op for op in emit.ops(fn) if op[0] == "CALL"):
            op[3] = remap[(k, op[3])]
        funcs.append(fn)
        origin.append(k)
    return funcs, origin


def _reads_fixed(image, starts, fixed):
    """The instructions of ``starts`` (in ``image``) whose data operand holds a byte of
    ``fixed``: not a branch, jump or call, whose operand is a target deciding the code."""
    fixed = masks.mask(at=fixed)
    out = set()
    for pc in starts:
        mn, mode = OPCODES[image[pc]]
        n = MODE_LEN[mode]
        if (
            mode != "rel"
            and mn not in ("JMP", "JSR")
            and fixed[(pc + np.arange(1, n)) & 0xFFFF].any()
        ):
            out.add(pc)
    return out


def _exit_tests(fn, pcs):
    """The ops of ``fn`` testing a side exit at an instruction of ``pcs``: those of that
    instruction ending in a ``CBRANCH`` to a block that deopts there."""
    blocks = fn["blocks"]
    for ops in (b["ops"] for b in blocks):
        for t, op in enumerate(ops):
            last = blocks[op[3]]["ops"][-1] if op[0] == "CBRANCH" and op[4] in pcs else None
            if last is None or last[0] != "CALLOTHER" or last[2][0] != ["c", op[4], 2]:
                continue
            yield from itertools.takewhile(lambda g, pc=op[4]: g[4] == pc, reversed(ops[:t]))


def _guard_symbols(funcs, pcs):
    """``funcs`` with the byte constants of each side exit's test at an instruction of
    ``pcs`` (:func:`_exit_tests`) made symbols ``["k", j, 1]``, and ``[(pc, value)]`` of the
    symbols: the bounds the lift draws from bytes init leaves constant are named by the
    ``.h``."""
    out = []
    for g in (g for fn in funcs for g in _exit_tests(fn, pcs)):
        for i, v in enumerate(g[2]):
            if v and v[0] == "c" and v[2] == 1:
                g[2][i] = ["k", len(out), 1]
                out.append((g[4], v[1]))
    return out


#: The facts a lift gives the layout, as :class:`Program` holds them.
_FACTS = ("sets", "bounds", "regs", "reach", "proven", "bounded", "addr_sets", "bases", "data")


def _raw(src):
    """``{name: dict}`` of the :data:`_FACTS` of ``src``, a lift or a :class:`Program`."""
    return {k: dict(getattr(src, k) or {}) for k in _FACTS}


def _facts(src):
    """The facts of ``src`` (:func:`_raw`) the layout reads (:meth:`printer.Module.fx`)."""
    fx = _raw(src)
    sets = {a: (min(v), max(v)) for a, v in fx.pop("sets").items() if v}
    fx["sets"] = {**fx.pop("bounds"), **sets}
    fx["regs"] = {pc: tuple(bytes(x) for x in r) for pc, r in fx["regs"].items()}
    return SimpleNamespace(**fx)


def lift(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    image,
    entries,
    volatile,
    facts=None,
    loaded=None,
    sensitive=(),
    states=(),
    prologue=None,
    devices=None,
    proof=None,
    tables=None,
    synthetic=None,
    under=None,
):
    """The static lift of ``entries`` as a :class:`Program` and its ``stats``; ``facts``
    give computed-jump targets only, ``loaded`` the ``(lo, hi)`` the program was loaded to,
    ``sensitive`` the volatile addresses whose throw-away reads are kept and ``devices`` what
    they answer (:mod:`deity_informant.devices`, None: any byte). With ``states``
    (:class:`awhbitahl.provenance.State`; none: from ``image``) the entries are lifted from
    every one, every byte their runs stored a variable but those the lift holds constant
    (``hold`` of :func:`.wholeprog.lift`: of one value in every state, written by no store), and
    (*Init*); ``prologue`` names the function replaying a state's volatile accesses.
    ``proof``, the run facts of every start state
    (:class:`awhbitahl.facts.Facts`), is held, its table extents those ``tables`` gives
    (:func:`translate`); ``synthetic`` (:class:`awhbitahl.synth.Synthesized`, or a callable
    of the table layout of the lift along the proof's runs alone giving one) joins its facts
    to the proof's for the code's paths and folds the sides it finds unreachable. ``under``
    (:class:`.underlay.Under`) tells the devices from the RAM below them."""
    if under is not None and proof is None:
        raise ValueError("run facts show what a bank port maps: it needs proof")
    if proof is None and tables not in (None, table_extents.NONE):
        raise ValueError("declared tables are placed by run facts: they need proof")
    image, entries = bytes(image), list(entries)
    played, state, other = entries, None, None
    kw = {"entry_sp": emit.ENTRY_REGS[3], "loaded": loaded, "fold": True, "devices": devices}
    if states:
        state = gather(image, list(states), volatile)
        image, other = _together(state)
    free = None if other is None else other.values()
    # The bytes init leaves, past what the entries' stores write: data the host holds.
    holds = [] if other is None else _held(other)

    given = None if proof is None else _given(proof, image, state)
    images = [image] if state is None else [x.tobytes() for x in state.states]
    if given is not None and given.banks is not None:
        given = underlay.flat(given, images)
    found = None if given is None else underlay.below(images, given, under, volatile)
    if found is not None:
        if found.port is None and found.ram.any():
            raise underlay.Unmapped("the program uses RAM below a device: its proof has to map it")
        # What a volatile address answers is by the port: any byte, not the device's alone.
        kw["devices"] = None

    spent = collections.Counter()

    def timed(part, f, *args):
        """``f(*args)``, its seconds added to ``part`` of ``spent`` and its call counted."""
        t = time.perf_counter()
        try:
            return f(*args)
        finally:
            spent[part] += time.perf_counter() - t
            spent[part, "calls"] += 1

    def entries_lift(paths, dead=(), guarded=(), fields=()):
        """The lift of the entries but init along ``paths``' runs (none: every reached
        instruction), the sides ``dead`` dropped, the bytes of one value no store writes held
        (``hold``), the stores ``guarded`` made only inside their objects, copies folded only
        where their cells lie in one of the ``fields``."""
        return wholeprog.lift(
            image,
            [q for q, _ in played],
            volatile,
            facts=facts if paths is None else run_evidence(facts, given, paths),
            sensitive=sensitive,
            free=free,
            hold=other is not None,
            holds=holds,
            started=other is not None,
            known=None if other is None else orbit_values(given, free, image),
            driven=None if other is None else {},
            ran=None if paths is None else sorted(paths.executed - unproven),
            ran_edges=() if paths is None else sorted(paths.edges),
            unreachable=[k for k, _ in dead],
            ran_accesses=(
                ()
                if paths is None
                else sorted((*k, sorted(at)) for k, at in paths.accesses.items())
            ),
            ran_data=() if paths is None else _pointed(paths),
            ran_states=_state_accesses(given) if paths is not None and given.states else (),
            ran_fetches=None if paths is None else paths.fetches,
            guarded=guarded,
            fields=fields,
            unproven=() if paths is None else paths.executed & unproven,
            proving=given.executed if unproven else (),
            **kw,
        )

    def layout_of(prog):
        """The table layout of the song set's facts over the index ranges of ``prog``'s code,
        None without proof or tables."""
        if given is None or tables == table_extents.NONE:
            return None, None
        funcs, _ = _ranked([prog])
        code = ranges.index_ranges(
            ranges.of_lift(
                image,
                prog.starts,
                prog.code,
                prog.jumps,
                {**prog.sets, **prog.opcodes},
                funcs,
                [q for q, _ in played],
                volatile,
                # The generated C enters every entry with the decimal flag clear.
                decimal=False,
            )
        )
        # The opcodes of code the start states differ in, which no store of the runs patches.
        ran, spans = underlay.memory(given, found, volatile)
        ran = replace(ran, fetches={**prog.opcodes, **(given.fetches or {})})
        args = (ran, images, [q for q, _ in played], spans, _register_names(devices), code)
        got = (
            table_extents.layout(*args) if tables is None else table_extents.declared(*args, tables)
        )
        return got, code

    unproven = frozenset()
    prog = timed("native", entries_lift, given)
    layout, code = timed("tables", layout_of, prog)
    if callable(synthetic) and given is not None:
        synthetic = timed("synthetic", synthetic, layout)
    paths = given if given is None or synthetic is None else synth.join(given, synthetic)
    if paths is not given and paths.banks is not None:
        paths = underlay.flat(paths, images)
    dead = _unreachable(synthetic) if given is not None else ()
    guarded = () if layout is None else sorted({r.pc for r in layout.overruns() if r.store})
    fields = () if layout is None else _fields(layout)
    unproven = _unproven(given, synthetic, paths)
    ran = {} if state is None or paths is None else _only_run(prog, given, paths)
    if ran:
        state.states[:, list(ran)] = list(ran.values())
        image, other = _together(state)
        free, holds = other.values(), _held(other)
    if paths is not given or guarded or fields or ran:
        prog = timed("native", entries_lift, paths, dead, guarded, fields)
    funcs, _ = _ranked([prog])
    fixed = frozenset(prog.held)
    starts = set(prog.starts)
    p = Program(funcs, played, image, starts, [tuple(v) for v in volatile])
    p.constant, p.jumps, p.written = frozenset(prog.code), dict(prog.jumps), list(prog.written)
    vars(p).update(_raw(prog))
    p.ptr_sets = {pc: set(w) for pc, w in prog.ptr_sets.items()}
    p.opcodes = dict(prog.opcodes)
    p.class_run = list(prog.class_run)
    p.classes = list(prog.classes)
    p.synthetic = synthetic if given is not None else None
    p.times = {k: spent[k] for k in ("tables", "synthetic", "native") if spent[k, "calls"]}
    p.lifts = spent["native", "calls"]
    if state is not None:
        p.init, p.fixed = (prologue, state), np.array(sorted(fixed), dtype=np.int64)
        p.init_stored = other.mask
        p.written += holds
    if given is not None:
        p.proof, p.paths = given, paths
        p.unreachable = dict(dead)
        p.extents, p.ranges = layout, code
        p.below = underlay.below(images, paths, under, volatile, given)
        p.unrun = unrun_code(p)
        p.data = _without(p.data, p.unrun)
    p.stores = {"entries": trapinfo.stores(prog)}
    p.names = None if devices is None else devices.names
    return p, prog.stats


def _register_names(devices):
    """The device register named at an address (its canonical one's), None without names."""
    if devices is None or devices.names is None:
        return None
    return lambda a: devices.names(devices.canon(a))


def _prologue(p):
    """The name of ``p``'s function replaying a start state's volatile accesses, or None."""
    return None if p.init is None else p.init[0]


def _fields(layout):
    """``[(address, field)]``: each byte of each field darc-cyty finds in the facts of
    ``layout`` (:func:`darc_cyty.cells.cells` over every byte, as it bounds synthetic runs),
    and each scalar cell it decides, a field of its own, the fields numbered: the copies a
    lift folds keep their cells in one field, so copies whose cell is a scalar in one and
    no cell in another do not fold."""
    got = decide_cells(layout, np.ones(0x10000, dtype=bool))
    fams = [[(int(b) + d) & 0xFFFF for b in bases] for bases, fs in got.structs for d in fs]
    fams += [[int(a)] for a in got.scalars]
    return sorted((a, i) for i, fam in enumerate(fams) for a in fam)


def _unproven(given, synthetic, paths):
    """The store instructions only synthetic runs make (``synthetic``'s facts, none of the
    song set's facts ``given`` run) whose stores ``paths``, the joined facts, prove at no
    address (awhbitahl's ``synth.unproven``): each is lowered as unrun, so a path to it deopts
    and it stores no byte, but where the lift folds it as a copy of one the song set runs."""
    if synthetic is None or paths is given:
        return frozenset()
    return frozenset(
        pc
        for pc, store in synthetic.facts.accesses
        if store and not paths.accesses.get((pc, True)) and not given.ran(pc)
    )


def _unreachable(synthetic):
    """``[((branch, target), why)]`` of the sides ``synthetic`` (``Synthesized``) finds the code
    alone rules out, none without it."""
    if synthetic is None:
        return []
    return sorted(
        ((s.branch, s.target), s.why) for s in synthetic.sides if s.outcome == "unreachable"
    )


def _given(proof, image, state):
    """``proof``, the facts of the runs from each start state (each state init leaves,
    ``state``, else ``image``), as many as there are start states."""
    starts = [image] if state is None else state.states
    if proof.states and len(proof.states) != len(starts):
        raise ValueError(f"facts of {len(proof.states)} states for {len(starts)} start states")
    return proof


def render(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
    p,
    header="cgen.h",
    prefix=None,
    lines=False,
    split=False,
    *,
    placed=False,
    compact=False,
    layout=None,
):
    """``(c, h_text, info)`` of :class:`Program` ``p``: MLIR, structured and printed;
    ``compact`` retains byte offsets, separate table bases and byte arithmetic for 8-bit targets.
    ``lines``: with ``#line`` markers (*Translation cost*); ``split``: ``c`` the translation
    units ``{file: text}`` (:mod:`.units`), else one text; ``placed``: each data block at its
    address (:func:`placement`); ``layout``: what to call the data (:class:`.layout.Layout`)."""
    times, t0 = {}, time.perf_counter()
    symbols, funcs = [], p.funcs
    if p.fixed is not None and p.fixed.size:
        funcs = copy.deepcopy(funcs)
        symbols = _guard_symbols(funcs, _reads_fixed(p.image, p.starts, p.fixed))
    text, traps, whys, regfile = emit.emit(
        funcs,
        p.entries,
        bool(p.sensitive),
        len(symbols),
        scratch_bytes(p, funcs),
        dead_pcs(p, funcs),
        None if p.below is None else (p.below, p.volatile),
    )
    run = mlir.runner(build=True) if prefix is None else prefix
    if run is None:
        raise RuntimeError("needs mlir-opt on PATH or Docker")
    top = mlir.parse(mlir.optimize(text, run, emit.procedures(funcs)))
    times["mlir"] = time.perf_counter() - t0
    t1 = time.perf_counter()
    insn = code_bytes(p.image, p.starts, p.opcodes)
    code, ran = insn.copy(), insn.copy()
    cells = np.zeros_like(code)
    tables = None
    if p.constant is not None:
        constant = masks.mask(at=p.constant)
        cells = code & ~constant
        code &= constant
        tables = constant & ~ran
    if p.unrun is not None:
        code |= p.unrun & ~cells
    loaded = p.loaded
    if loaded is None:
        loaded = masks.hull(code)
    pairs = pointer_pairs(p.image, p.starts)
    fixed = code

    def held(b):
        """``b`` holding the values init leaves in the bytes it leaves constant."""
        b = np.frombuffer(bytes(b), np.uint8).copy()
        if p.fixed is not None:
            b[p.fixed] = np.frombuffer(p.image, np.uint8)[p.fixed]
        return b

    data = p.image
    mem = Memory(held(data), code, p.volatile, loaded, p.sensitive, pairs, tables, p.written, cells)
    if p.below is not None:
        mem.vol &= ~p.below.ram
    mem.init = bytes(data)
    mod = printer.Module(top, mem)
    mod.compact = compact
    mod.proof, mod.placing = p.proof, placed
    if p.proof is not None:
        mod.paths = _paths(p)
        mod.path_accesses = mod.paths.accesses
    mod.extents = p.extents
    mod.names = p.names
    mod.live = masks.mask(p.live)
    mod.insn, mod.fixed = ran, fixed
    if p.fixed is not None:
        folded = masks.mask(at=p.fixed)
        mod.folded = (folded, p.image, folded & insn)
    mod.symbols = symbols
    mod.below = p.below
    if p.init is not None:
        mod.init_stored, mod.starts = p.init_stored, p.init[1].states
        if p.below is not None:
            states = p.init[1].states
            mod.init_stored = p.init_stored | p.below.ram & (
                states != np.frombuffer(p.image, np.uint8)
            ).any(axis=0)
    # Promotion candidates: the cells and the other variable bytes inside the code span.
    lo, hi = mem.code_span
    mod.cells = cells.copy()
    mod.opcodes = {
        int(a): sorted(v) for a, v in sorted((p.sets or {}).items()) if a in p.starts and cells[a]
    }
    mod.forms = p.opcodes or {}
    mod.cells[lo:hi] |= ~mem.constant[lo:hi] & ~mem.vol[lo:hi]
    mod.lifted = {f"f{j}": (fn["pc"], list(fn.get("copies", ()))) for j, fn in enumerate(p.funcs)}
    mod.lifted.update({name: (pc, []) for pc, name in p.entries})
    mod.served = {f"f{j}": fn["served"] for j, fn in enumerate(p.funcs) if fn.get("served")}
    mod.copy_pcs = printer.CopyRows(
        {
            f"f{j}": {q: pcs for pcs in fn.get("copy_pcs", ()) for q in pcs if q}
            for j, fn in enumerate(p.funcs)
        }
    )
    vars(mod).update(vars(_facts(p)))
    mod.regfile = regfile = [r for r, _ in regfile]
    mod.kpos = regfile.index(emit.KREG) if emit.KREG in regfile else None
    if layout is not None:
        mod.locate = layout.locate
    if layout is not None and layout.kinds:
        mod.enums = Enums(layout, mod)
    mod.combine(run)
    mod.prune()
    mod.partition()
    times["layout"] = time.perf_counter() - t1
    t2 = time.perf_counter()
    mod.structure()
    times["structure"] = time.perf_counter() - t2
    t1 = time.perf_counter()
    fns = mod.functions()
    used, helpers = set(mod.uses.symbols), set(mod.uses.helpers)
    var_spans, mapped = mod.var_spans()
    helpers |= ({"oob_rd"} if mod.uses.checked else set()) | ({"cgen_var"} if mapped else set())
    if helpers & {"oob_rd", "rd", "codechk"} and mem.held:
        used.add("CODE")
    regions = sorted(
        mod.uses.regions
        | (set(range(len(mem.regions))) if helpers & {"oob_rd", "rd", "wr", "oob_wr"} else set())
    )
    mem.displaced = _displaced(mem, mod, fns)
    runtime, access = (mod.marks.add(("tag", f)) for f in ("runtime", "access"))
    c = [units.Part((runtime, PROLOGUE.format(header=header)), units.EVERY)]
    if mod.hw_names:
        c.append(units.Part((runtime, _hw_defines(mod.hw_names)), units.EVERY))
    states = ()
    if p.proof is not None and not helpers & packing.FINDERS:
        read = _pointer_reads(p)
        mod.whole_views |= _unplaced(mod, p.proof, read)
        states = [{**read, **at} for at in p.proof.states]
    mem.searched = mod.searched()
    for b in sorted(mem.blocks_used & mem.searched) if states else ():
        c.append(units.Part((runtime, packing.IX.format(b=b)), units.EVERY))
    c.append(units.Part((runtime, "CGEN_STORAGE"), units.STATE))
    for x in mod.state_c():
        c.append(units.Part(_tagged(x, runtime), units.STATE if x.name else units.HEADER))
    ram = mod.stored()
    ram = True if ram is None else ram
    var_at = mod.var_lvalues()
    dispatch, unheld = _dispatch(mem, helpers, used, var_at, mod.init_stored, ram)
    if dispatch:
        given = frozenset(HELPERS) & (
            helpers | {"oob_rd", "oob_wr"} | ({"cgen_var_at"} if mod.var_at else set())
        )

        def runtime_c(ext):
            return "\n".join(
                _dispatch(mem, helpers, set(used), var_at, mod.init_stored, ram, ext)[0]
            )

        protos = tuple(HELPERS[n]() for n in sorted(given))
        c.append(units.Part((access, runtime_c), units.CODE, given, frozenset(), protos))
    c += [units.part(_tagged(x, access)) for x in mod.block_c()]
    c += [
        units.part(_tagged(_checked_reader(j, j in var_spans), access))
        for j in sorted(mod.uses.checked)
    ]
    if _prologue(p) is not None:
        name, _ = p.init
        init_c = "\n".join(_init_c(name))
        c.append(
            units.Part((mod.marks.add(("tag", "runtime")), init_c), units.CODE, frozenset({name}))
        )
    c += [
        units.part(
            x,
            (
                units.STATE
                if isinstance(x, c_ast.Decl) and not isinstance(x.type, c_ast.FuncDecl)
                else units.CODE
            ),
        )
        for x in fns
    ]
    named = None if layout is None else Names(layout, mod, c)
    c = c if named is None else [named.part(x) for x in c]
    accesses, unsited = {}, set()
    c_text, order = cn.render(
        units.single(c), mod.marks.recs, pieces=mod.pieces, accesses=accesses, unsited=unsited
    )
    if states:
        _check_sited(mod, unsited)
    for b in mod.one_run_blocks() if p.proof is not None else ():
        mem.direct.add(b)
    times["print"] = time.perf_counter() - t1
    trap_info = trapinfo.trap_info(
        funcs,
        traps,
        whys,
        mod.uses.traps,
        {
            "stores": p.stores or {},
            "jumps": p.jumps or {},
        },
    )
    emission, line = cost.emission(mod, order, trap_info)
    line = line if lines else None
    entries = [name for _, name in p.entries] + ([] if _prologue(p) is None else [p.init[0]])
    stem = header.rsplit(".", 1)[0]

    def unit_of(e):
        if e is units.STATE:
            return f"{stem}_state.c"
        return f"{stem}_{'shared' if e is None else e.removeprefix('cgen_')}.c"

    files, extern = None, []
    if split:
        parts, head = units.split(c, entries, unit_of)
        files = {u: cn.render(xs, mod.marks.recs, line)[0] for u, xs in sorted(parts.items())}
        extern = ["CGEN_EXTERN", *(cn.Printer(mod.marks.recs).visit(d) + ";" for d in head)]
    elif lines:
        c_text = cn.render(units.single(c), mod.marks.recs, line)[0]

    placements = {}

    def header_of(state_bytes, writes, k=0):
        """The ``.h`` of start state ``k``, whose memory is ``state_bytes``."""
        mem.init = bytes(held(state_bytes))
        mem.packs, extents = _packs(mem, mod, c_text, states[k]) if states else ({}, {})
        at = placement(mem, mod, mem.packs, extents) if placed else None
        placements[k] = at
        store = [] if named is None else named.header()
        store += _storage(mem, used, helpers, regions, at)
        if at is not None:
            objects = {key for key in mod.uses.objects if len(key) == 2 and key[0] in at}
            store += placed_h(at, objects)
        run = p.proof.states[k] if p.proof is not None and len(p.proof.states) > k else None
        store += _objects_h(
            mem, mod.dobjs, mem.packs, extents, run, mod.arrays | mod.mirrored, mod.ext_len
        )
        store += _overrun_h(mod.dobjs, mod.ext_len, mod.ext_end)
        store += mod.state_h()
        store += _block_objects_h(mem, mod, mem.packs, extents)
        store += _rows_h(mem, mod)
        store += ([] if writes is None else _io_h(writes)) + unheld
        for name, text in (("CGEN_IX", IX), *lookaside.MACROS.items()):
            store += text.splitlines() if name in used else []
        traps_h = [key[1] for key in traps]
        text = _header(mem, used, traps_h, mod.konsts, store + extern, set(regions))
        return cn.format_h(text if named is None else named.value(text))

    if p.init is None:
        headers = {None: header_of(data, None)}
    else:
        st = p.init[1]
        headers = {
            a: header_of(st.states[k], _io_rows(st, k, p.sensitive), k)
            for k, a in enumerate(st.labels)
        }
    h_text = next(iter(headers.values()))
    objects_info = {
        b: {
            "objects": mod.block_objects(b)[0],
            "names": [f"O{b}_{j}" for j in range(len(mod.block_objects(b)[0]))],
            "direct": sum(j is not None for j in mod.block_objects(b)[1].values()),
            "searched": sum(j is None for j in mod.block_objects(b)[1].values()),
        }
        for b in sorted(mem.blocks_used)
        if mod.block_objects(b)[1]
    }
    info = {
        "times": times,
        "state_moves": playloop.info(mod.calls_do, mod.elements_do, mod.turns_do),
        "arrays": {name: a for a, (name, _, _) in mod.dobjs.items() if name in mod.arrays},
        "objects": {
            name: {"address": a, "state": name in mod.arrays}
            for a, (name, _, _) in mod.dobjs.items()
        },
        "rows": {
            name: dict(zip(("array", "offset"), row.nearest()), stride=row.stride)
            for name, row in mod.row_names.items()
        },
        "words": {low.removesuffix("_lo"): [low, high] for low, high in mod.words.items()},
        "idioms": {k: mod.idioms[k] for k in ("add", "sub", "shl", "shr", "store")},
        "regions": mem.regions,
        "code_span": mem.code_span,
        "code_held": mem.held,
        "blocks": {
            b: {
                "org": mem.blocks[b][0],
                "len": mem.blocks[b][1] - mem.blocks[b][0],
                "padding": [
                    (mem.blocks[b][0] + int(lo), mem.blocks[b][0] + int(lo) + int(n) - 1)
                    for lo, n in masks.runs(mem.padding(b))
                ],
            }
            for b in sorted(mem.blocks_used)
        },
        "traps": {k: key for key, k in traps.items() if k in mod.uses.traps},
        "trap_info": trap_info,
        "trap_kinds": trapinfo.count_kinds(trap_info),
        "overruns": sorted(mod.extent_sites(), key=lambda o: o["pc"]),
        "unbounded": p.unbounded(),
        "unmirrored": sorted(mod.unmirrored),
        "reads": mod.reads(),
        "certified": None if p.proof is None else p.proof.summary(),
        "runtime_traps": {OOB_TRAP: "unheld"} if helpers & OOB_HELPERS else {},
        "status": sorted(c.name for c in mod.entries if c.f.reads_status()),
        "emission": emission,
        "unknown_access": mem.unknown,
        "jumps": p.jumps or {},
        "ptr_sets": {pc: sorted(w) for pc, w in sorted((p.ptr_sets or {}).items())},
        "structure": dict(mod.made),
        "provenance": {
            **mod.prov,
            "functions": _files(mod.prov.get("functions", {}), c, entries, unit_of, split),
            "cells": [int(a) for a in np.flatnonzero(cells)],
            "classes": folds.records(
                p.classes,
                p.proof,
                None if p.proof is None else _paths(p),
                p.synthetic,
                mod.prov.get("functions", {}),
            ),
        },
        "fixed": [] if p.fixed is None else p.fixed.tolist(),
        "headers": headers,
        "state": {
            "cells": mod.state.counts(cells),
            "span": mod.state.counts(mod.cells & ~cells),
            "vars": {mod.var_ref(a): a for a in sorted(mod.state.at)},
            "opcodes": {
                a: {
                    "values": v,
                    "name": mod.var_ref(a),
                    "enum": list((mod.enum_of(a) or {}).values()),
                }
                for a, v in mod.opcodes.items()
            },
        },
    }
    if not split:
        info["provenance"]["constructs"] = constructs.access_records(
            c_text, accesses, None if p.proof is None else _paths(p), p.proof, p.addr_sets
        )
    if objects_info:
        info["block_objects"] = objects_info
    if p.extents is not None:
        info["extents"] = mod.extents_info()
    if placed:
        labels = [None] if p.init is None else list(p.init[1].labels)
        info["placed"] = {a: placements[k] for k, a in enumerate(labels)}
    if named is not None:
        info = named.info(info)
    return (files if split else c_text), h_text, info


def _together(state):
    """``(image, starts)`` the start states ``state`` are lifted as: the first one's memory, and
    they with the bytes the others hold otherwise free, song data being no constant of the
    code either."""
    return state.states[0].tobytes(), state.with_states(state.states[1:])


def _held(starts):
    """The ``[lo, hi)`` runs of the bytes ``starts`` leave free."""
    return [(a, a + n) for a, n in masks.runs(starts.mask)]


def _only_run(prog, given, paths):
    """``{addr: value}``: the bytes the runs of ``given`` only execute where the start states
    differ in them (``prog.ran_code``), but for those the runs only ``paths`` holds take."""
    ran = prog.ran_code
    if not ran:
        return ran
    taken = {(pc + i) & 0xFFFF for pc in paths.executed - given.executed for i in range(3)}
    return {a: v for a, v in ran.items() if a not in taken.union(*paths.accesses.values())}


def _state_accesses(given):
    """Per value of a start state's byte the lift takes (``free``: every state's, then every
    one's but the first's again) the accesses of the state's own runs in the song set's facts
    ``given``."""
    each = [[(*k, at) for k, at in state.items()] for state in given.states]
    return each + each[1:]


def _pointed(paths):
    """``[(pc, addresses)]``: the data addresses of each load of ``paths`` through a pointer, its
    access after the pointer's two (:attr:`awhbitahl.facts.Facts.slots`)."""
    return [(pc, at) for (pc, store, i), at in (paths.slots or {}).items() if i == 2 and not store]


def orbit_values(given, free, image):
    """``{addr: values}``: per byte of ``free`` the certified runs store (the song set's facts
    ``given``), every value it holds at any call over the runs: the facts' ``cells``;
    of a byte only fetched as an instruction byte, the values its fetches take (``fetches``);
    of a byte of a ``(zp),Y`` pointer pair, its byte of the pointers its loads read through
    (``bases``). A byte no run stores keeps its start value, as does one none of these
    bound."""
    if given is None or not free:
        return {}
    facts = given
    stored, loaded = set(), set()
    for (_, store), at in facts.accesses.items():
        (stored if store else loaded).update(at)
    out = {a: set(v) for a, v in (facts.cells or {}).items() if a in free and a in stored}
    for a, v in (facts.fetches or {}).items():
        if a in free and a in stored and a not in loaded:
            out.setdefault(a, set()).update(v)
    pairs, bases = {}, facts.bases or {}
    last = {}
    for pc, store, i in bases:
        if not store and OPCODES.get(image[pc], ("", ""))[1] == "indy":
            last[pc] = max(i, last.get(pc, i))
    for pc, i in last.items():
        got, q = bases[(pc, False, i)], image[(pc + 1) & 0xFFFF]
        pairs.setdefault(q, set()).update(b & 0xFF for b, _ in got)
        pairs.setdefault((q + 1) & 0xFF, set()).update(b >> 8 for b, _ in got)
    for a, v in pairs.items():
        if a in free and a in stored and a not in out:
            out[a] = v
    return {a: sorted(v) for a, v in sorted(out.items())}


def _paths(p):
    """The facts of ``p``'s code paths: the song set's joined with the synthetic ones, else
    the song set's."""
    got = getattr(p, "paths", None)
    return p.proof if got is None else got


def unrun_code(p):
    """The instruction bytes of the code no run of ``p``'s paths takes (cloudchaymber's
    ``frontier``) that no access of them takes and the start states hold alike: code,
    constant, though never lifted."""
    paths = _paths(p)
    sides = frontier.frontier(p.image, paths.executed, paths.edges, paths.fetches)
    got = code_bytes(p.image, {pc for s in sides for pc in s.unrun})
    got[[a for at in paths.accesses.values() for a in at]] = False
    if p.init is not None:
        states = p.init[1].states
        got[(states != states[:1]).any(axis=0)] = False
    return got


def _without(data, mask):
    """The data block runs ``{(pc, store): [(lo, hi)]}`` (``hi`` exclusive) of ``data`` less
    the bytes of ``mask``."""
    out = {}
    for k, rs in (data or {}).items():
        got = [(lo + s, lo + s + n) for lo, hi in rs for s, n in masks.runs(~mask[lo:hi])]
        if got:
            out[k] = got
    return out


def dead_pcs(p, funcs):
    """The PCs of the instructions lifted only as another copy of their class ran
    (``class_run``) where the run facts show none of the copies the code serves
    (``copy_pcs``) ran, synthetic runs among them: they never run, so each traps."""
    if p.proof is None or not p.class_run:
        return frozenset()
    rows = {q: row for fn in funcs for row in fn.get("copy_pcs", ()) for q in row if q}
    kept, paths = {pc for pc, _ in p.class_run}, _paths(p)
    return frozenset(
        pc for pc in kept if not any(paths.ran(q) for q in rows.get(pc, [pc]) if q is not None)
    )


def scratch_bytes(p, funcs):
    """The scratch bytes of the lifted ``funcs`` that live in no memory, with ``p``'s run
    facts: the bytes the facts hold scratch (every run stores them before it loads them, so
    no value lives across entries), whatever their address, that some load of ``funcs``
    takes and none takes across a call (:func:`stored_locally`: no value lives across one,
    so the byte is a local of each function and never an argument or a result), outside the
    code, every access of the lifted ``funcs`` that the facts have reach them taking them at a
    constant address. An access at another address reaches the
    bytes its instruction's facts give (every copy's), but for the pointer of a ``(zp),Y`` its
    constant operand names. The two cells of a word (:func:`regions.pointer_pairs`) share one
    storage: where either stays memory both do. Every other byte is state and stays memory."""
    if p.proof is None:
        return frozenset()
    paths = _paths(p)
    keep = set(paths.scratch) & stored_locally(funcs)
    keep -= set(np.flatnonzero(code_bytes(p.image, p.starts)))
    stored = {a for (_, store), at in paths.accesses.items() if store for a in at}
    for fn in funcs:
        rows = {q: row for row in fn.get("copy_pcs", ()) for q in row if q}
        for op in emit.ops(fn):
            if op[0] not in ("LOAD", "STORE") or op[2][0][0] == "c":
                continue
            if len(op) < 5:
                return frozenset()
            for q in rows.get(op[4], (op[4],)):
                if q is not None:
                    keep -= paths.addresses([q]) - _pointer(p.image, q, fn, stored, paths)
    return frozenset(_whole_words(keep, pointer_pairs(p.image, p.starts)))


def _whole_words(keep, pairs):
    """``keep`` without each byte of a pair (``{lo: hi}``: cells an instruction uses as one
    word) whose other byte it lacks: the two cells of a word share one storage."""
    keep, grown = set(keep), True
    while grown:
        grown = False
        for lo, hi in pairs.items():
            if (lo in keep) != (hi in keep):
                keep -= {lo, hi}
                grown = True
    return keep


def stored_locally(funcs):
    """The bytes some load of lifted ``funcs`` takes at a constant address that every path
    through each function stores at a constant address before it loads one there since its
    entry or its last call of a function (callees followed) touching the byte: no value of
    such a byte enters a function or comes back from a call."""
    touched = [_touched(fn) for fn in funcs]
    grown = True
    while grown:
        grown = False
        for i, fn in enumerate(funcs):
            for op in emit.ops(fn):
                if op[0] == "CALL" and not touched[op[3]] <= touched[i]:
                    touched[i] |= touched[op[3]]
                    grown = True
    summary = {i: (set(), frozenset()) for i in range(len(funcs))}
    cut = dict(enumerate(touched))
    exposed, loaded = set(), set()
    for i, fn in enumerate(funcs):
        exposed |= _first_accesses(fn, summary, cut=cut)[0]
        loaded |= _load_bytes(emit.ops(fn))
    return loaded - exposed


def _touched(fn):
    """The bytes lifted function ``fn`` loads or stores at a constant address."""
    return _load_bytes(emit.ops(fn), ("LOAD", "STORE"))


def _bytes(op):
    """The bytes ``LOAD`` or ``STORE`` ``op`` at a constant address takes: one where it is a
    throw-away read, which has no value."""
    val = op[2][1] if op[0] == "STORE" else op[1]
    return {(op[2][0][1] + i) & 0xFFFF for i in range(1 if val is None else val[2])}


def _walk(fn, b, must, summary, cut=None):
    """``(edges, exposed, returned)`` of block ``b`` of lifted function ``fn`` entered with the
    bytes ``must`` stored: ``[(successor, stored)]``, the bytes it loads before storing, and
    the stored bytes at a return (None: none). With ``cut`` (per function index, the bytes it
    and its callees touch) a call forgets the stores of the bytes its callee touches, and its
    callee's loads are the callee's own."""
    must, exposed, ret, edges = set(must), set(), None, []
    for op in fn["blocks"][b]["ops"]:
        name = op[0]
        if name in ("LOAD", "STORE") and op[2][0][0] == "c":
            at = _bytes(op)
            if name == "LOAD":
                exposed |= at - must
            else:
                must |= at
        elif name == "CALL" and cut is not None:
            must -= cut.get(op[3], set())
        elif name == "CALL":
            callee, stored = summary.get(op[3], (set(), None))
            exposed |= callee - must
            if stored is None:
                return edges, exposed, ret
            must |= stored
        elif name in ("BRANCH", "CBRANCH"):
            edges.append((op[3], frozenset(must)))
            if name == "BRANCH":
                return edges, exposed, ret
        elif name == "BRANCHIND":
            edges += [(blk, frozenset(must)) for _, blk in fn["tables"][op[3]]]
            return edges, exposed, ret
        elif name == "RETURN":
            return edges, exposed, frozenset(must)
        elif name == "CALLOTHER" and op[3] != "codechk":
            return edges, exposed, ret
    edges.append((b + 1, frozenset(must)))
    return edges, exposed, ret


def _first_accesses(fn, summary, graph=None, cut=None):
    """``(exposed, stored)`` of lifted function ``fn``: the bytes some path loads at a
    constant address before storing there, and those every path to a return stores (None:
    no path returns), with ``summary`` the callees' (indexed as ``funcs``), or with ``cut``
    each call forgetting what its callee touches (:func:`_walk`)."""
    graph = Graph.of_ir(fn) if graph is None else graph

    def transfer(b, must):
        return _walk(fn, b, must, summary, cut)[0]

    def edge(_, to, q, must, __):
        return must if q == to else None

    IN = solve(graph, MustSet, transfer, {0: frozenset()}, refine=edge).IN
    exposed, ret = set(), None
    for b, must in IN.items():
        _, more, got = _walk(fn, b, must, summary, cut)
        exposed |= more
        if got is not None:
            ret = set(got) if ret is None else ret & got
    return exposed, ret


def _load_bytes(ops, kinds=("LOAD",)):
    """The bytes the accesses of ``kinds`` (``LOAD``, ``STORE``) at constant addresses among
    ``ops`` take."""
    out = set()
    for op in ops:
        if op[0] in kinds and op[2][0][0] == "c":
            out |= _bytes(op)
    return out


def _pointer(image, pc, fn, stored, paths):  # pylint: disable=too-many-arguments
    """The zero-page pointer bytes the ``(zp),Y`` at ``pc`` of a function no copies fold
    reads at its operand, which no store of ``stored`` patches, and nowhere as its data (the
    accesses of ``paths`` after the pointer's two); none for any other instruction or where
    ``paths`` does not tell its accesses apart."""
    if fn.get("copies") or OPCODES[image[pc]][1] != "indy" or (pc + 1) & 0xFFFF in stored:
        return set()
    slots = paths.slots or {}
    if (pc, False, 1) not in slots:
        return set()
    zp = image[(pc + 1) & 0xFFFF]
    data = slots.get((pc, False, 2), frozenset()) | paths.accesses.get((pc, True), frozenset())
    return {zp, (zp + 1) & 0xFF} - data


def _files(funcs, parts, entries, unit_of, split):
    """Provenance ``funcs`` (``{name: record}``), each with the ``file`` defining it: its
    unit when ``split``, else the one ``.c`` (None)."""
    reach = units.owners(parts, entries)
    out = {}
    for name, rec in funcs.items():
        who = reach.get(name, frozenset())
        unit = unit_of(next(iter(who))) if len(who) == 1 else unit_of(None)
        out[name] = {**rec, "file": unit if split else None}
    return out


#: The runtime's helpers lifted code calls: their prototypes.
HELPERS = {
    "rd": lambda: cn.function("rd", "uint8_t", [("a", "uint16_t")]),
    "wr": lambda: cn.function("wr", "void", [("a", "uint16_t"), ("v", "uint8_t")]),
    "oob_rd": lambda: cn.function("oob_rd", "uint8_t", [("a", "uint16_t")]),
    "oob_wr": lambda: cn.function("oob_wr", "void", [("a", "uint16_t"), ("v", "uint8_t")]),
    "io_touch": lambda: cn.function("io_touch", "void", [("a", "uint16_t")]),
    "codechk": lambda: cn.function("codechk", "uint8_t", [("a", "uint16_t"), ("v", "uint8_t")]),
    "cgen_var_at": lambda: cn.function("cgen_var_at", "uint8_t *", [("a", "uint16_t")]),
}


def translate(  # pylint: disable=too-many-arguments
    image,
    entries,
    volatile,
    sensitive_reads=(),
    facts=None,
    *,
    loaded=None,
    header="cgen.h",
    prefix=None,
    states=(),
    prologue=None,
    devices=None,
    lines=False,
    split=False,
    proof=None,
    placed=False,
    tables=None,
    synthetic=None,
    info_path=None,
    compact=False,
    live=(),
    under=None,
    layout=None,
):
    """``(c_text, h_text, info)`` of the program in ``image`` (the whole address space) called
    at ``entries`` (``(pc, name)``, ``A`` the argument) with ``volatile`` ``[(lo, hi)]`` I/O
    ranges whose reads at ``sensitive_reads`` (and the reads ``devices`` says change the
    device) are kept and ``devices`` what they answer; ``facts`` supply computed-jump targets
    only; the entries are lifted from every one of ``states``
    (:class:`awhbitahl.provenance.State`; none: from ``image``), one ``.c`` for all, the ``.h``
    each state's by its label (``info["headers"]``, ``h_text`` the first's), ``prologue`` the
    name of the function replaying its volatile accesses;
    ``compact`` retains byte offsets, separate table bases and byte arithmetic for 8-bit targets.
    ``live`` ``[(lo, hi)]`` are the bytes the caller reads between calls, whose stores are kept
    though no entry reads them back (*Live bytes*; not with ``proof``);
    ``lines`` marks the ``.c`` with ``#line`` directives (*Translation cost*); ``split`` gives
    it as translation units ``{file: text}`` (:mod:`.units`); ``proof`` gives what
    every run of the translation does and prints no check those facts show never fails
    (*Certified facts*), the caller's facts certified from every one of ``states``
    (awhbitahl's ``runfacts.certify``); ``placed`` puts each data block at an address, its
    most read object at that object's origin (``info["placed"]``);
    ``tables`` gives the proof's table extents (*Table extents*): None those
    :func:`darc_cyty.extents.layout` detects, a :class:`darc_cyty.extents.Declaration` (or its
    JSON form) the declared ones, :data:`darc_cyty.extents.NONE` none; ``synthetic``
    (awhbitahl's ``synth.Synthesized``, or a callable of the song set's table layout giving
    one) shapes the code's paths alone (:func:`lift`); ``under`` (:class:`.underlay.Under`)
    tells the devices from the RAM below them, by ``proof``; ``layout``
    (:class:`.layout.Table` each, or tuples of its fields) names the program's data (*Layout
    names*); ``info_path`` is where to write
    :func:`info_json` of ``info``, and the construct records beside it (:mod:`.constructs`)."""
    if proof is not None and live:
        raise ValueError("run facts decide the bytes read: live bytes need proof=None")
    layout = Layout(layout) if layout else None
    t0 = time.perf_counter()
    wholeprog.phase_times()
    jf = jump_facts(facts, image) if facts is not None else None
    if devices is not None:
        sensitive_reads = sorted(set(sensitive_reads) | set(devices.sensitive(volatile)))
    p, stats = lift(
        image,
        entries,
        volatile,
        jf,
        loaded,
        sensitive_reads,
        states,
        prologue,
        devices,
        proof,
        tables,
        synthetic,
        under,
    )
    p.sensitive, p.loaded, p.live = tuple(sensitive_reads), loaded, tuple(live)
    lift_time = time.perf_counter() - t0
    phases = wholeprog.phase_times()
    c, h, info = structure.deep(
        render,
        p,
        header,
        prefix,
        lines,
        split,
        placed=placed,
        compact=compact,
        layout=layout,
    )
    parts = {f"lift.{k}": v for k, v in (p.times or {}).items()}
    info["times"] = {"lift": lift_time, **parts, **info["times"]}
    info["lifts"] = p.lifts
    info["phase_times"] = phases
    info["facts_edges"] = list(jf.edges) if jf is not None else []
    info["stats"] = stats
    info["starts"] = sorted(p.starts)
    song = [] if proof is None else masks.runs(certified.song_data(proof, image))
    info["song_data"] = [[lo, lo + n - 1] for lo, n in song]
    info["prologue"] = None if _prologue(p) is None else "replayed"
    info["unreachable"] = [[b, t, why] for (b, t), why in sorted((p.unreachable or {}).items())]
    paths = getattr(p, "paths", None)
    info["paths"] = (
        None
        if paths is None
        else {
            "executed": sorted(int(pc) for pc in paths.executed),
            "edges": sorted([int(a), int(b)] for a, b in paths.edges),
        }
    )
    if isinstance(c, str):
        info["provenance"]["constructs"].extend(
            constructs.records(c, info, p.image, None if p.proof is None else _paths(p))
        )
    if info_path is not None:
        infojson.write(info, info_path)
        if isinstance(c, str):
            constructs.write(info["provenance"]["constructs"], constructs.sidecar(info_path))
    return c, h, info

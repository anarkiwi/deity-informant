"""The C runtime a translation carries: the helpers that find a byte by its address, and the
``.h``'s tables of the bytes no array holds."""

from __future__ import annotations

import numpy as np
from cloudchaymber import masks
from pycparser import c_ast

from . import cnodes as cn
from .cnodes import hexes
from .header import dispatch_arrays, held_slices
from .regions import background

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


def _unheld_wr(spans, has_ram):
    """``cgen_unheld_wr``: the write of ``v`` at ``a`` where no region holds it, exact as
    :func:`_unheld` reads it back or a trap (``OOB_TRAP``): a byte a store may write
    (``cgen_ram``) takes it; a constant byte of a held span ``spans`` or of the program, or
    one outside every store's addresses, keeps its value or traps."""
    out = ["static __attribute__((noinline)) void cgen_unheld_wr(uint16_t a, uint8_t v) {"]
    for j in spans:
        out += [f"if ({_inside(f'C{j}')}) {{", f"if (C{j}[a - C{j}_ORG] != v)"]
        out += [f"trap(0x{OOB_TRAP:04X});", "return;", "}"]
    if has_ram:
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
    tables = ["static const uint8_t *const OOB_AT[] = {CGEN_ARRAYS};"] + [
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


def _unheld_h(
    mem, used, cases, program, ram=None, storage=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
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
    writable = rest & ram if ram is not None else None
    has_ram = writable is not None and writable.any()
    if ram is not None:
        kinds.append(("RAM", writable, np.zeros_like(held)))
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
            if storage is not None and runs:
                storage["RAM"] = {
                    "kind": "runtime",
                    "address": 0,
                    "backing": "RAM",
                    "offset": 0,
                    "mutable": True,
                    "static": True,
                    "bytes": max(1, sum((n for _, n in runs))),
                    "runs": [[int(o), int(o + n)] for o, n in runs],
                }
            at = np.cumsum([0] + [n for _, n in runs])
            data = b"".join(bytes(mem.image[o : o + n]) for o, n in runs)
            out += [
                f"#define CGEN_RAM_AT {hexes(at[:-1], 0) or '0'}",
                f"#define CGEN_RAM_N {len(data)}",
                f"#define CGEN_RAM_INIT {hexes(data) or '0'}",
            ]
            rest &= ~mask
    entries, pool = background(mem.image, rest)
    out += [
        f"#define CGEN_BG_{k} {hexes((e[i] for e in entries), 0)}"
        for i, k in enumerate(("ORG", "AT", "M"))
    ]
    return out + [f"#define CGEN_BG_INIT {hexes(pool)}"], has_ram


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


def runtime_dependencies(mem, helpers, used, regions):
    """Arrays used by the access helpers, including the macro dispatch tables."""
    spans = range(len(mem.held)) if "CODE" in used else ()
    arrays = dispatch_arrays(regions, held_slices(mem, used), spans)
    names = set()
    if helpers & {"rd", "oob_rd"}:
        names.update(arrays["ARRAYS"])
    if helpers & {"wr", "oob_wr"}:
        names.update(arrays["REGIONS"])
    if helpers & {"wr", "oob_wr", "codechk"}:
        names.update(f"C{j}" for j in spans)
    return frozenset(names)


def access_helpers(
    mem, helpers, used, cases, program, ram, ext=False, storage=None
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
    slices = held_slices(mem, used)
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
        h, has_ram = _unheld_h(
            mem, used, cases if var else (), program, ram if writes else None, storage
        )
        out += UNHELD + (RAM if has_ram else []) + _unheld(has_ram)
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
        out += _unheld_wr(spans, has_ram) + _wr(vol, "cgen_var" in helpers, ext, below)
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


def checked_reader(j, var):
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


def prologue_c(name):
    """The prologue ``name``: the state's volatile writes and sensitive reads, in order, from
    the ``.h`` (``CGEN_IO_INIT``); the state's memory is the ``.h``'s data."""
    return [f"void {name}(void) {{", "CGEN_IO_INIT", "}"]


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

"""The ``.h`` of one start state: where each array, object and row lies, and its bytes."""

from __future__ import annotations

import collections

import numpy as np

from . import cnodes as cn, packing, printer, rows as table_rows
from .cnodes import hexes

#: The ``.h``'s element of array ``a`` at a 16-bit offset ``b`` plus a byte index ``y``, modulo
#: 2^16 as the 6502's ``(zp),Y`` wraps: with 16-bit pointers the array's place at ``b``
#: indexed by ``y``, which the compiler can make a ``(zp),Y``.
IX = """#if UINTPTR_MAX == 0xFFFF
#define CGEN_IX(a, b, y) ((a) + (uint16_t)(b))[y]
#else
#define CGEN_IX(a, b, y) (a)[(uint16_t)((uint16_t)(b) + (y))]
#endif"""


def held_slices(mem, used):
    """Per region, the held span it is a slice of (none unless ``used`` holds the code)."""
    return [mem.holding(org, org + n - 1) if "CODE" in used else None for org, n in mem.regions]


def _data_bits(mem, lo, hi):
    """The span's data mask ends at its last constant byte."""
    return int(np.flatnonzero(mem.constant[lo:hi]).max(initial=-1)) + 1


def header_text(mem, used, traps, konsts, store, regions=None):
    """The ``.h``: origins, lengths and initial bytes of the regions (bytes only of those the
    ``.c`` uses, ``regions``, where given; those inside a held span are its slices), of the
    blocks (laid out as ``mem.packs`` gives, :mod:`.packing`) and of the held spans when
    ``used``, the constant bytes ``konsts`` the ``.c`` reads by name and the arrays' ``store``."""
    packs = mem.packs
    out, slices = [
        "#ifndef CGEN_DATA_H",
        "#define CGEN_DATA_H",
        "#include <stdint.h>",
    ], held_slices(mem, used)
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
            n = _data_bits(mem, lo, hi)
            bits = np.packbits(mem.owner[lo : lo + max(n, 1)] >= 0, bitorder="little")
            out += [f"#define C{j}_BITS {n}", f"#define C{j}_DATA_INIT {hexes(bits)}"]
    if "IMG_ORG" in used:
        out.append(f"#define IMG_ORG 0x{mem.loaded[0]:04X}")
    out += [f"#define {k} 0x{v:02X}" for k, v in sorted(konsts.items())]
    out.append(f"#define CGEN_TRAPS {hexes(traps, 4)}")
    return "\n".join([*out, *store, "#endif"]) + "\n"


def _block(mem, lo, hi):
    """The block array the ``.c`` uses holding ``[lo, hi)``, else None."""
    b = mem.block_of(lo, hi - 1)
    return b if b in mem.blocks_used else None


#: The type of an array the ``.c`` indexes from a place far below its start
#: (:func:`displaced_arrays`): llvm-mos reduces that place to a byte where it has put the array
#: in zero page, so the array names its section.
CONST_DATA = '__attribute__((section(".rodata"))) const uint8_t'
DATA = '__attribute__((section(".data"))) uint8_t'


#: How far below its start an array in zero page may be indexed from: llvm-mos places its 32
#: imaginary registers there below any.
ZP_SLACK = 32


def displaced_arrays(mem, mod, fns):
    """The arrays (``Rk``, ``Cj``) the functions ``fns`` or a span's reader index, themselves or
    through a view, from a place more than :data:`ZP_SLACK` below their start."""
    views = {name: k for name, k, _ in mod.dobjs.values()}
    slices = held_slices(mem, mod.uses.symbols)
    out = {f"C{j}" for j in mod.uses.checked}
    for name in cn.displaced(fns, ZP_SLACK):
        k = views.get(name, name)
        out.add(k if isinstance(k, str) else f"C{k[1]}" if isinstance(k, tuple) else f"R{k}")
    return out | {f"C{j}" for k, j in enumerate(slices) if j is not None and f"R{k}" in out}


def _type(mem, name):
    """The type array ``name`` is defined with."""
    return DATA if name in mem.displaced else "uint8_t"


def _block_size(block, runs):
    """Bytes allocated for a whole or packed block."""
    return block[1] - block[0] if runs is None else sum(z - a for a, z in runs)


def readonly(mod, used, helpers, regions):
    """Arrays with no writable use through any view of the same allocation."""
    mem = mod.mem
    slices = held_slices(mem, used)
    roots = {}
    for name, (org, size) in _arrays(mem).items():
        b = _block(mem, org, org + size)
        roots[name] = f"B{b}" if b is not None else name
    for k, j in enumerate(slices):
        if j is not None:
            roots[f"R{k}"] = roots[f"C{j}"]
    writes = mod.uses.writable.copy()
    writes.update(f"B{b}" for b, j in mod.uses.objects if f"O{b}_{j}" in writes)
    for name, place, _ in mod.dobjs.values():
        if name in writes:
            writes.add(_array(place))
    if helpers & {"wr", "oob_wr"}:
        writes.update(f"R{k}" for k in regions)
    writable = {roots.get(name, name) for name in writes}
    immutable = (set(roots.values()) | {f"B{b}" for b in mem.blocks_used}) - writable
    return immutable | {name for name, root in roots.items() if root in immutable}


def storage_h(mem, used, helpers, regions, placed=None, inventory=None, *, frozen=()):
    """The ``.h``'s arrays, laid out by where the state puts its data: ``CGEN_STORAGE`` (the
    ``.c`` defines them by it) holds the held spans, the ``regions`` not inside one and the
    spans' data bits; a region inside a span is its slice; ``rd`` and ``wr`` find them by
    the ``CGEN_ARRAYS`` and ``CGEN_REGIONS`` lists; ``CGEN_EXTERN`` declares them (a block
    laid out as ``mem.packs`` gives); where ``placed`` (:func:`placement`) is given, built
    with ``CGEN_PLACED`` they leave its blocks out, at their addresses.

    ``inventory`` records each declaration and view by name. A declaration backs itself,
    a view names its physical backing and its offset there (None for a packed-out origin).
    Addresses and view lengths refer to the original image, block sizes to packed storage.
    Each searched packed block also defines two static index arrays (:data:`packing.IX`)."""
    packs = mem.packs
    spans = range(len(mem.held)) if "CODE" in used else range(0)
    defs, out, slices = [], [], held_slices(mem, used)

    def record(name, kind, org, size, backing=None, offset=0):
        inventory[name] = {
            "kind": kind,
            "address": None if org is None else int(org),
            "bytes": int(size),
            "backing": backing or name,
            "offset": None if offset is None else int(offset),
            "mutable": kind not in ("mask", "index") and name not in frozen,
            "static": kind == "index",
        }

    def array(name, kind, org, size, span=None):
        b = _block(mem, org, org + size)
        runs = packs.get(b)
        if span is not None and runs is None:
            out.append(f"#define {name} (C{span} + ({name}_ORG - C{span}_ORG))")
        elif b is not None:
            out.append(packing.view(b, runs, name, org))
        else:
            defs.append((_type(mem, name), name, f"{name}_LEN", f"{name}_INIT"))
        if inventory is None:
            return
        if b is not None:
            offset = org - mem.blocks[b][0] if runs is None else packing.place(runs, org)
            record(name, kind, org, size, f"B{b}", offset)
        elif span is not None:
            record(name, kind, org, size, f"C{span}", org - mem.held[span][0])
        else:
            record(name, kind, org, size)

    for b in sorted(mem.blocks_used):
        name = f"B{b}"
        defs.append((DATA, name, f"{name}_LEN", f"{name}_INIT"))
        if inventory is not None:
            record(name, "block", mem.blocks[b][0], _block_size(mem.blocks[b], packs.get(b)))
            if (runs := packs.get(b)) is not None:
                inventory[name]["runs"] = [[int(a), int(z)] for a, z in runs]
                if b in mem.searched:
                    for part in ("lo", "pos"):
                        record(f"cgen_{part}_b{b}", "index", None, 2 * len(runs))
            if placed is not None and b in placed:
                inventory[name]["placed_address"] = int(placed[b]["addr"])
    for j in spans:
        lo, hi = mem.held[j]
        array(f"C{j}", "held", lo, hi - lo)
    for k in regions:
        array(f"R{k}", "region", *mem.regions[k], slices[k])
    for j in spans if "codechk" in helpers else ():
        if j in slices:
            name = f"C{j}_DATA"
            defs.append(("const uint8_t", name, "", f"{name}_INIT"))
            if inventory is not None:
                record(name, "mask", None, max(1, (_data_bits(mem, *mem.held[j]) + 7) // 8))
    defs = [
        (
            typ if name not in frozen else CONST_DATA if typ == DATA else "const uint8_t",
            name,
            dim,
            init,
        )
        for typ, name, dim, init in defs
    ]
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


def objects_h(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    mem, dobjs, packs, extents, acc=None, written=(), proven=None, inventory=None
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
        else:
            ext = None if acc is None else packing.extent((org, org + n), base, pcs, acc)
            size = org + n - base if acc is None else (0 if ext is None else ext[1] - base)
            size = proven.get(base, size)
        if inventory is not None:
            parent = inventory[_array(k)]
            root = inventory[parent["backing"]]
            offset = packing.place(packs[b], base) if b in packs else base - root["address"]
            inventory[name] = {
                "kind": "object",
                "address": int(base),
                "bytes": int(size),
                "backing": parent["backing"],
                "offset": offset,
                "mutable": name in written,
                "static": False,
            }
        if b in packs:
            out.append(f"#define {name}_LEN {size}")
            out.append(packing.view(b, packs[b], name, base, typed))
            continue
        out.append(f"#define {name}_LEN {size}")
        arr = _array(k)
        at = f"{arr} + ({name}_ORG - {arr}_ORG)"
        out.append(f"#define {name} {packing.typed_view(at, typed)}")
    return out


def rows_h(mem, mod):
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


def overrun_h(dobjs, lengths, ends):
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


def check_sited(mod, unsited):
    """Raises ``ValueError`` where the ``.c`` names an array of a block its header keeps only as
    far as its recorded sites reach (:func:`state_packs`) at an access that is none of them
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


def pointer_reads(p):
    """``{(pc, False): addresses}``: the pointer bytes the jumps the proven runs took read, by
    the lift's address sets; the facts record no read of them."""
    return {
        k: {a for x, y in runs for a in range(x, y)}
        for k, runs in (p.addr_sets or {}).items()
        if not k[1] and k not in p.proof.accesses and p.proof.ran(k[0])
    }


def unplaced(mod, proof, read):
    """The arrays the ``.c`` names at a site the proven runs took that neither they nor ``read``
    (:func:`pointer_reads`) place the accesses of: a header must keep them whole."""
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


def state_packs(mem, mod, text, acc):
    """``(packs, extents)``: per block the runs of one state's layout (:func:`packing.parts`;
    its accesses ``acc``, the ``.c`` ``text``), and per object base its extent: an array the
    ``.c`` names only by its sites' offsets is an object from its origin, any other whole; one
    a site of no instruction (operations the lift fused, whose reads no fact places) names
    also from its origin to the last byte such a site may reach (``view_ends``); one holding a
    site's own operand (``view_operands``), which no access records, also to that operand; one
    a site no run of the state takes names at one address (:func:`_fixed`), to that byte. The
    rows the ``.c`` reads are each one view, from their first byte to the last of any field."""
    names, packs, extents = packing.named(text), {}, {}
    names.update(row["region"] for row in mod.access_aliases.values())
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
        size = _block_size(mem.blocks[b], packs.get(b))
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


def block_objects_h(mem, mod, packs, extents, state=0):
    """The ``.h`` lines of the objects of the data blocks the ``.c`` reads
    (:meth:`printer.Module.block_objects`): each one's length, origin and place in its block, as
    one state lays it out (its extent in ``extents``) where ``packs`` does, else whole. Where
    pointers are 16-bit the place is less the origin, so a read adds one constant."""
    out, near, far = [], [], []
    for key in sorted(k for k in mod.uses.objects if k[0] in mem.blocks_used):
        b, name = key[0], "O" + "_".join(map(str, key))
        lo, hi = _object_extent(mod, packs, extents, key)
        if key in mod.bindings:
            lo = mod.bindings[key][state]
            out.append(f"#define {name}_LEN {hi - lo}")
            kind = packing.WRITTEN if name in mod.uses.writable else packing.CONST
            out.extend(
                [f"#define {name}_ORG 0x{lo:04X}", packing.view(b, packs.get(b), name, lo, kind)]
            )
            continue
        out.append(f"#define {name}_LEN {hi - lo}")
        view = packing.view(b, packs.get(b), name, lo, packing.CONST)
        far += [f"#define {name}_ORG 0x{lo:04X}", view]
        at = view.removeprefix(f"#define {name} ").replace(f"{name}_ORG", f"0x{lo:04X}")
        near += [
            f"#define {name}_ORG 0",
            f"#define {name} (({packing.CONST} *)((uintptr_t){at} - 0x{lo:04X}))",
        ]
    if not near:
        return out
    return [*out, "#if UINTPTR_MAX == 0xFFFF", *near, "#else", *far, "#endif"]


def io_rows(st, k, sensitive):
    """``[(addr, value, write)]``: run ``k`` of init ``st``'s volatile writes and its reads
    of the ``sensitive`` addresses, in order."""
    keep = set(sensitive)
    return [(x, v, w) for x, v, w in st.io[k] if w or x in keep]


def io_h(rows):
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

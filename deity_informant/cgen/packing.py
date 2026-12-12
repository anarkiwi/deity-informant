"""Per-state layout of the data blocks: a state's header holds only the bytes of a block it needs.

It needs the arrays the ``.c`` names there whole, each object from its base to the last byte its
sites reach, and every other byte its run facts access. The ``.c`` reads a block as
``Bb[Bb_IX(a)]``: the address less the origin when whole, else ``cgen_ixb``'s part search.
"""

from __future__ import annotations

import re

import numpy as np

from .. import masks
from .cnodes import hexes

#: Helpers that find an array by an address alone: where the ``.c`` has one, blocks stay whole.
FINDERS = frozenset({"rd", "wr", "oob_rd", "oob_wr", "cgen_var", "codechk"})
#: Code bytes of a block's reader ``B<b>r``: its call frame, the index of the block, its return.
READER = 10
#: Code bytes a site saves calling a reader indexed directly in place of indexing a region inline.
SITE = 6
#: Code bytes of the part search ``cgen_ix<b>`` a layout of several segments calls.
SEARCH = 8
#: ``.h`` bytes a segment of a packed layout takes: a 16-bit ``CGEN_B<b>_LO`` and ``_POS``.
SEGMENT = 4
#: Most bytes between two objects one site reads both of that join them: past it, a search.
JOIN = 128

IX = """__attribute__((unused)) static const uint16_t cgen_lo_b{b}[] = {{CGEN_B{b}_LO}};
__attribute__((unused)) static const uint16_t cgen_pos_b{b}[] = {{CGEN_B{b}_POS}};
__attribute__((noinline, unused)) static uint16_t cgen_ix{b}(uint16_t a) {{
  uint8_t i = sizeof cgen_lo_b{b} / sizeof *cgen_lo_b{b} - 1;
  while (a < cgen_lo_b{b}[i]) {{
    --i;
  }}
  return a - cgen_lo_b{b}[i] + cgen_pos_b{b}[i];
}}"""


def named(text):
    """The region and held-span arrays (``Rk``, ``Cj``) the ``.c`` text names."""
    return set(re.findall(r"\b([RC]\d+)\b", text))


def parts(block, views, objects, acc):
    """``(runs, extents)`` of block ``(lo, hi)`` for one state: the runs of the bytes it needs
    (the ``views`` ``[(org, n)]`` whole, the ``objects`` ``{base: pcs}``, its accesses ``acc``
    ``{(pc, store): addresses}``) and per object base its extent, None where no site runs."""
    lo, hi = block
    need = np.zeros(hi - lo, dtype=bool)
    for org, n in views:
        need[max(org - lo, 0) : max(min(org + n, hi) - lo, 0)] = True
    at = np.array(sorted({a for xs in acc.values() for a in xs}), dtype=np.int64)
    need[at[(at >= lo) & (at < hi)] - lo] = True
    extents = {}
    for base, pcs in objects.items():
        extents[base] = ext = extent((lo, hi), base, pcs, acc)
        if ext is not None:
            need[ext[0] - lo : ext[1] - lo] = True
    runs = [(lo + int(a), lo + int(a) + int(n)) for a, n in masks.runs(need)]
    return runs or [(lo, lo + 1)], extents


def extent(span, base, pcs, acc):
    """``[lo, hi)`` from object base ``base`` to the last byte of ``span`` (``(lo, hi)``) its
    sites ``pcs`` access in one state's run (``acc``, :func:`parts`), None where none runs."""
    got = hull(span, pcs, acc)
    return (min(base, got[0]), max(base + 1, got[1])) if got else None


def place(runs, addr):
    """The position of ``addr`` in the packed ``runs``, else None."""
    pos = 0
    for a, b in runs:
        if a <= addr < b:
            return pos + addr - a
        pos += b - a
    return None


def pays(block, layouts, sites, searched=True):
    """Whether making block ``(lo, hi)`` an array read by its reader at ``sites``, laid out as
    each state's ``layouts`` (its runs; none: whole), saves more bytes than its reader costs:
    indexed directly (one segment each, :func:`block_h`), each site saves; else the part search
    and the segment tables add to it. Read only as objects (not ``searched``), any saving pays."""
    lo, hi = block
    saved = hi - lo - max((sum(z - a for a, z in runs) for runs in layouts), default=hi - lo)
    if not searched:
        return saved > 0
    segments = max((len(runs) for runs in layouts), default=1)
    if segments > 1:
        return saved > READER + SEARCH + SEGMENT * segments
    return saved + SITE * sites > READER


def read_objects(sets, join=JOIN):
    """``(extents, at)``: the objects ``[(lo, hi)]`` (``hi`` exclusive) the reader sites
    ``{key: addresses}`` read, the hulls of the sets that overlap or touch, and per site its
    object, None where its set spans objects more than ``join`` bytes apart (a searched read).
    A site spanning objects closer than that joins them."""
    runs = {
        key: [(int(a), int(a) + int(n)) for a, n in masks.runs(masks.mask(at=list(got)))]
        for key, got in sets.items()
    }
    extra, extents = [], []
    while True:
        extents = _merged([r for rs in runs.values() for r in rs] + extra)
        grown = False
        for rs in runs.values():
            touched = [e for e in extents if e[0] < rs[-1][1] and rs[0][0] < e[1]]
            gaps = [b[0] - a[1] for a, b in zip(touched, touched[1:])]
            whole = (rs[0][0], rs[-1][1])
            if len(touched) > 1 and max(gaps) <= join and whole not in extra:
                extra.append(whole)
                grown = True
        if not grown:
            break
    at = {}
    for key, rs in runs.items():
        js = [j for j, e in enumerate(extents) if e[0] <= rs[0][0] and rs[-1][1] <= e[1]]
        at[key] = js[0] if js else None
    return extents, at


def state_objects(sets, per, join=JOIN):
    """:func:`read_objects` of reader sites read in several start states, their addresses
    over every state ``sets`` and in each ``per``: sites one state's objects join share an
    object, whose extent is the hull of its sites' ``sets``; a site one state reads through
    the part search is searched in all."""
    keys = list(sets)
    parent = {k: k for k in keys}

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    searched = set()
    for state in per:
        _, at = read_objects(state, join)
        first = {}
        for key, j in at.items():
            if j is None:
                searched.add(key)
            elif j in first:
                parent[root(key)] = root(first[j])
            else:
                first[j] = key
    groups = {}
    for key in keys:
        if key not in searched:
            groups.setdefault(root(key), []).append(key)
    hulls = sorted(
        (min(sets[k][0] for k in ks), max(sets[k][-1] for k in ks) + 1, r)
        for r, ks in groups.items()
    )
    at = {key: None for key in keys}
    for j, (_, _, r) in enumerate(hulls):
        for key in groups[r]:
            at[key] = j
    return [(a, z) for a, z, _ in hulls], at


def _merged(ivs):
    """The intervals ``ivs`` (``hi`` exclusive) merged where they overlap or touch, ascending."""
    return [(a, a + n) for a, n in masks.runs(masks.mask(ivs))]


def hull(span, pcs, acc):
    """``[lo, hi)``: the hull of the bytes of ``span`` (``(lo, hi)``) sites ``pcs`` access in
    one state's run (``acc``, :func:`parts`), None where none runs."""
    lo, hi = span
    got = [a for pc in pcs for s in (False, True) for a in acc.get((pc, s), ()) if lo <= a < hi]
    return (min(got), max(got) + 1) if got else None


def block_h(b, block, runs, init, direct=False, searched=True):
    """The ``.h`` lines of block ``b`` (``(lo, hi)``, initial bytes ``init``) laid out as
    ``runs`` (None: whole, indexed by the address less the origin; one run where ``direct``:
    by the address less the run's origin; packed, no part search unless ``searched``)."""
    lo, hi = block
    out = [f"#define B{b}_ORG 0x{lo:04X}"]
    if runs is None:
        return out + [
            f"#define B{b}_LEN {hi - lo}",
            f"#define B{b}_INIT {hexes(init)}",
            f"#define B{b}_IX(a) ((uint16_t)((a) - B{b}_ORG))",
        ]
    packed = b"".join(init[a - lo : z - lo] for a, z in runs)
    poss = np.cumsum([0] + [z - a for a, z in runs])[:-1]
    out += [f"#define B{b}_LEN {len(packed)}", f"#define B{b}_INIT {hexes(packed)}"]
    if not searched:
        return out
    return out + [
        f"#define CGEN_B{b}_LO {', '.join(f'0x{a:04X}' for a, _ in runs)}",
        f"#define CGEN_B{b}_POS {', '.join(str(int(p)) for p in poss)}",
        (
            f"#define B{b}_IX(a) ((uint16_t)((a) - 0x{runs[0][0]:04X}))"
            if direct and len(runs) == 1
            else f"#define B{b}_IX(a) cgen_ix{b}(a)"
        ),
    ]


def view(b, runs, name, org, typed=None):
    """The ``.h`` definition of array ``name`` from ``org`` in block ``b`` laid out as ``runs``
    (None: whole); where ``typed`` (its element type), a pointer to the object's own bytes
    (:func:`typed_view`)."""
    if runs is None:
        at = f"B{b} + ({name}_ORG - B{b}_ORG)"
    else:
        pos = place(runs, org)
        at = f"B{b} + {0 if pos is None else pos}"
    return f"#define {name} {typed_view(at, typed) if typed else f'({at})'}"


#: The element type of a data object the ``.c`` only reads, and of one it writes.
CONST, WRITTEN = "const uint8_t", "uint8_t"


def typed_view(at, typed=CONST):
    """A data object's view at pointer expression ``at`` into the array holding it: a pointer
    to its own bytes of type ``typed`` (:data:`CONST` where the ``.c`` never writes them)."""
    return f"(({typed} *)({at}))"

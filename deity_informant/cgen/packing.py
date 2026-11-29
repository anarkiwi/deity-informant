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
    lo, hi = span
    got = [a for pc in pcs for s in (False, True) for a in acc.get((pc, s), ()) if lo <= a < hi]
    return (min(base, *got), max(base, *got) + 1) if got else None


def place(runs, addr):
    """The position of ``addr`` in the packed ``runs``, else None."""
    pos = 0
    for a, b in runs:
        if a <= addr < b:
            return pos + addr - a
        pos += b - a
    return None


def pays(block, layouts, sites):
    """Whether making block ``(lo, hi)`` an array read by its reader at ``sites``, laid out as
    each state's ``layouts`` (its runs; none: whole), saves more bytes than its reader costs:
    indexed directly (one segment each, :func:`block_h`), each site saves; else the part search
    and the segment tables add to it."""
    lo, hi = block
    saved = hi - lo - max((sum(z - a for a, z in runs) for runs in layouts), default=hi - lo)
    segments = max((len(runs) for runs in layouts), default=1)
    if segments > 1:
        return saved > READER + SEARCH + SEGMENT * segments
    return saved + SITE * sites > READER


def block_h(b, block, runs, init, direct=False):
    """The ``.h`` lines of block ``b`` (``(lo, hi)``, initial bytes ``init``) laid out as
    ``runs`` (None: whole, indexed by the address less the origin; one run where ``direct``:
    by the address less the run's origin)."""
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
    return out + [
        f"#define B{b}_LEN {len(packed)}",
        f"#define B{b}_INIT {hexes(packed)}",
        f"#define CGEN_B{b}_LO {', '.join(f'0x{a:04X}' for a, _ in runs)}",
        f"#define CGEN_B{b}_POS {', '.join(str(int(p)) for p in poss)}",
        (
            f"#define B{b}_IX(a) ((uint16_t)((a) - 0x{runs[0][0]:04X}))"
            if direct and len(runs) == 1
            else f"#define B{b}_IX(a) cgen_ix{b}(a)"
        ),
    ]


def view(b, runs, name, org):
    """The ``.h`` definition of array ``name`` from ``org`` in block ``b`` laid out as ``runs``
    (None: whole)."""
    if runs is None:
        return f"#define {name} (B{b} + ({name}_ORG - B{b}_ORG))"
    pos = place(runs, org)
    return f"#define {name} (B{b} + {0 if pos is None else pos})"

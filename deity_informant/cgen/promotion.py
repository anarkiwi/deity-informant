"""Which of darc-cyty's cells the lift can print as variables."""

from __future__ import annotations

import numpy as np
from darc_cyty.cells import Cells


def spacing(els, unit):
    """The even spacing of the elements ``els`` an index steps through in order, a multiple of
    the ``unit`` it counts by, else None."""
    gaps = set(np.diff(els).tolist())
    gap = gaps.pop() if len(gaps) == 1 else 0
    return gap if gap > 0 and unit and not gap % unit else None


def one_place(cells, addresses, index):
    """Whether one scalar or one field can express the whole access."""
    if len(set(addresses)) == 1:
        return True
    place = cells.field_of(addresses)
    return place is not None and (index is None or spacing(place[2], index[3]) is not None)


def expressible(decided, found, why):
    """darc-cyty's cells ``decided`` less those the lift cannot reach as variables: a byte some
    other access touches (``why``), or one an access of ``found`` (``(func, op, addresses,
    index)``) reaches at addresses of no one scalar or field, or at elements its index gives no
    even spacing of (:func:`spacing`); a field goes whole."""
    bad = set(np.flatnonzero(why).tolist())
    st = decided
    while True:
        for _, _, one, v in found:
            if one_place(st, one, v):
                continue
            if any(a in st.at for a in one):
                bad.update(one)
        drop = {(p[0], p[2]) for a, p in st.at.items() if p is not None and a in bad}
        scalars = [a for a in st.scalars if a not in bad]
        structs = [
            (b, [d for d in fs if (s, d) not in drop]) for s, (b, fs) in enumerate(st.structs)
        ]
        out = Cells(
            scalars,
            [x for x in structs if x[1]],
            st.why,
            [a for a in st.unread if a not in bad],
        )
        out.mirrors, out.unmirrorable = st.mirrors, st.unmirrorable
        if len(out.at) == len(st.at) and len(out.unread) == len(st.unread):
            return out
        st = out


def read_in_c(st, found, seen):
    """``st`` with its cells no lifted load reads moved to ``unread``: no load of ``found``
    (``(func, op, addresses, _)``) reads them, no other lifted load reaches them (``seen``, a
    mask) and no view read sees them through a mirror. What they hold is never observed in
    the C, as where the lift forwards a self-modified operand's value or switches on the
    index a patched jump's target was read by, though the machine fetches it."""

    def key(a):
        p = st.at[a]
        return a if p is None else (p[0], p[2])

    mirrored = {a for m in st.mirrors for a in range(m.lo, m.hi + 1)}
    read = {key(a) for a in st.at if seen[a] or a in mirrored}
    for _, o, one, _ in found:
        if o.name != "memref.load":
            continue
        if (p := st.field_of(one)) is not None:
            read.add(p[:2])
        read.update(key(a) for a in set(one) & st.at.keys())
    gone = [a for a in st.at if key(a) not in read]
    if not gone:
        return st
    structs = [(b, [d for d in fs if (s, d) in read]) for s, (b, fs) in enumerate(st.structs)]
    out = Cells(
        [a for a in st.scalars if a in read],
        [x for x in structs if x[1]],
        st.why,
        sorted({*st.unread, *gone}),
    )
    out.mirrors, out.unmirrorable = st.mirrors, st.unmirrorable
    return out


class UnexpressedCell(ValueError):
    """A self-modified instruction byte darc-cyty decides a cell that the lift cannot reach
    as a variable."""


def patched_kept(decided, kept, patched):
    """Raise :class:`UnexpressedCell` for each cell of ``decided`` that ``kept`` (the cells
    :func:`expressible` keeps) drops and ``patched`` (the self-modified instruction bytes)
    holds: the lift would leave it a byte of memory where darc-cyty decided a variable."""
    lost = sorted(a for a in decided.at if a not in kept.at and a not in kept.unread and patched[a])
    if lost:
        raise UnexpressedCell(
            "self-modified code cells no lifted access reaches as a variable: "
            + ", ".join(f"${a:04X}" for a in lost)
        )

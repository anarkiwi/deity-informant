"""Memory oracles: what a load may read (docs/flow.md, *Memory*).

:class:`CodeOnly` knows the code's constant bytes; :class:`Facts` the values the certified runs
give each memory operand (the value flow). Run facts reach an analysis only through these.
"""

from __future__ import annotations

from jennings import isa

from .. import masks

from .graph import operand
from .lattice import ByteSet
from .semantics import of

__all__ = ["CodeOnly", "Facts", "check", "held", "held_values", "operand_values", "stored_values"]

INDEXED = {"absx": 1, "zpx": 1, "absy": 2, "zpy": 2}


def held(a, volatile=()):
    """Whether an analysis follows the byte at ``a``: none of the stack page or ``volatile``."""
    return not 0x100 <= a < 0x200 and not masks.within(a, volatile)


class CodeOnly:
    """The code alone: ``consts`` ``{address: byte}`` of the instructions no store writes, and
    the ``volatile`` ranges; no run's values."""

    def __init__(self, consts=None, volatile=()):
        self.consts = dict(consts or {})
        self.volatile = tuple(tuple(r) for r in volatile)
        self.values, self.rows, self.stores = {}, {}, {}

    def held(self, a):
        """Whether the analysis follows the byte at ``a``."""
        return held(a, self.volatile)


class Facts(CodeOnly):
    """The certified runs :class:`deity_informant.extents.Program` ``P``: per memory operand
    the bytes it holds in the runs, per indexed load per index its entry's (:func:`operand_values`),
    per store the bytes the bytes it writes hold (:func:`stored_values`).
    """

    def __init__(self, P):
        super().__init__({}, P.volatile)
        self.values, self.rows = operand_values(P)
        self.stores = stored_values(P)


def held_values(P, a, img):
    """The bytes (a :class:`.ByteSet`) address ``a`` holds in the runs ``P`` from start image
    ``img``: its own where no store writes it, else the facts' stored values; None where
    neither bounds it (volatile, the stack page, a stored byte of no proven values)."""
    if not held(a, P.volatile):
        return None
    if a in P.stored:
        got = P.f.cells.get(a)
        return None if not got else sum(1 << (v & 0xFF) for v in set(got))
    return 1 << img[a]


def _reads(P, pc):
    """``[(image, addresses)]``: per start state of ``P`` the addresses the data load of the
    instruction at ``pc`` reads from it (its last load slot); every state's together where the
    facts keep no state's own."""
    per = [
        (m, st.get((pc, False), frozenset()), ss)
        for m, st, ss in zip(P.memories, P.f.states, P.f.state_slots or [{}] * len(P.memories))
    ]
    if len(per) != len(P.memories) or not per:
        loads = [at for _, st, at in P.accesses(pc) if not st]
        return [(m, loads[-1] if loads else frozenset()) for m in P.memories]
    out = []
    for m, at, ss in per:
        slots = sorted((i, x) for (q, st, i), x in ss.items() if q == pc and not st)
        out.append((m, slots[-1][1] if slots else at))
    return out


def operand_values(P):  # pylint: disable=too-many-locals
    """``({pc: bytes}, {pc: rows})`` of the runs ``P``: per executed instruction taking a memory
    operand's (or patched immediate's) value the bytes it holds, each bounded (:func:`held_values`);
    per indexed load of those per index its entry's (every byte where never read)."""
    out, rows = {}, {}
    for pc, fs in P.insn.items():
        r = of(fs[0]["mn"], fs[0]["mode"])
        if (
            len(fs) > 1
            or r.value not in ("load", "lax", "arith", "logic")
            or r.mode in ("impl", "acc")
        ):
            continue
        if r.mode == "imm":
            got = P.f.fetches.get(pc + 1) if pc + 1 in P.stored else None
            if got:
                out[pc] = sum(1 << (v & 0xFF) for v in set(got))
            continue
        base = operand(P.mem, pc, isa.MODE_LEN[r.mode], lambda a: a not in P.stored)
        table = None
        if r.value in ("load", "lax") and r.mode in INDEXED and base is not None:
            table = [0] * 256
        acc, ok, seen = 0, False, set()
        for image_, at in _reads(P, pc):
            for a in at:
                v = held_values(P, a, image_)
                if v is None:
                    break
                acc |= v
                ok = True
                if table is not None:
                    y = (a - base) & (0xFF if r.mode in ("zpx", "zpy") else 0xFFFF)
                    if y < 256:
                        table[y] |= v
                        seen.add(y)
            else:
                continue
            ok = False
            break
        if ok:
            out[pc] = acc
            if table is not None:
                rows[pc] = [table[y] if y in seen else ByteSet.top for y in range(256)]
    return out, rows


def stored_values(P):
    """``{pc: bytes}`` of the runs ``P``: per executed store of one form, not to the stack, the
    bytes every byte it writes holds in the runs (:func:`held_values`), so the byte it stores
    is one of them; absent where some byte it writes is unbounded."""
    out = {}
    for pc, fs in P.insn.items():
        r = of(fs[0]["mn"], fs[0]["mode"])
        if len(fs) > 1 or not r.stores or r.stack:
            continue
        at = set()
        for _, store, got in P.accesses(pc):
            if store:
                at |= got
        acc = 0
        for a in at:
            v = held_values(P, a, None) if a in P.stored else None
            if v is None:
                break
            acc |= v
        else:
            if at:
                out[pc] = acc
    return out


def check(ranges, observed):
    """``[(site, outside)]``: the sites ``observed`` ``{site: index values}`` (sites
    ``(pc, store)``) a run indexes outside the range ``ranges`` ``{pc: Range}`` gives them."""
    out = []
    for k, ix in sorted(observed.items()):
        r = ranges.get(k[0])
        if r is not None:
            past = sorted(set(ix) - set(r.values))
            if past:
                out.append((k, past))
    return out

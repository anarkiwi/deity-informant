"""Presentation types from executed pointer constructions and VIC-II register snapshots."""

from collections import defaultdict

from deity_informant_6502.call_layout import ENCODING, RETURN_BIAS
from deity_informant_analysis.flow.graph import LEN
from deity_informant_analysis.masks import mask

from .display import snapshot
from .extents import observed

_INDEXED = {ENCODING["LDA", m]: ENCODING["STA", m] for m in ("absx", "absy")}
_JUMP = ENCODING["JMP", "ind"]
_WRITE = ENCODING["STA", "indy"]
_PUSH = ENCODING["PHA", "impl"]
_SAVE = ENCODING["STA", "zp"]


def _chain(pc, facts, mem, pred, written, length):
    """A linear sequence with no other entry after the first instruction."""
    path = []
    for _ in range(length):
        op = mem[pc]
        end = pc + int(LEN[op])
        if path and pred[pc] != {path[-1]}:
            return None
        if (
            pc not in facts.executed
            or end > len(mem)
            or written.intersection(range(pc, end))
            or set((facts.fetches or {}).get(pc, ())) != {op}
        ):
            return None
        path.append(pc)
        pc = end & 65535
    return path


def _offsets(facts, mem, pc, store=False):
    base = mem[pc + 1] | mem[pc + 2] << 8
    return base, {a - base for a in facts.accesses.get((pc, store), ())}


def _pair(path, facts, mem):
    """LDA indexed pairs feeding a zero-page indirect access or an RTS frame."""
    a, first, b, second, use = path
    if mem[a] != mem[b]:
        return None
    ops = mem[first], mem[second], mem[use]
    if ops == (_PUSH, _PUSH, ENCODING["RTS", "impl"]):
        return b, a, "RTS"
    if ops[:2] == (_SAVE, _SAVE) and mem[use] in (ENCODING["LDA", "indy"], _WRITE, _JUMP):
        ptr = mem[use + 1]
        if mem[use] == _JUMP and mem[use + 2]:
            return None
        stores = (facts.accesses.get((p, True), ()) for p in (first, second))
        if 2 <= ptr < 255 and all(set(s) == {v} for s, v in zip(stores, (ptr, ptr + 1))):
            return a, b, "JMP" if mem[use] == _JUMP else f"(${ptr:02X}),Y"
    return None


def _text(facts, mem, cells, screen, pred, written):
    """Immutable source bytes delivered to the text matrix by matching indexed sites."""
    for pc in sorted(facts.executed):
        store = _INDEXED.get(mem[pc])
        path = store and _chain(pc, facts, mem, pred, written, 2)
        if not path or mem[path[1]] != store:
            continue
        base, offsets = _offsets(facts, mem, pc)
        dest, indices = _offsets(facts, mem, path[1], True)
        if offsets != indices or not offsets or min(offsets) < 0 or max(offsets) > 255:
            continue
        for i in offsets:
            src, dst = (base + i) & 65535, (dest + i) & 65535
            if (
                screen <= dst < screen + 1000
                and dst in cells
                and src in cells
                and src not in written
            ):
                yield src, f"screen text source at ${pc:04X} for matrix ${screen:04X}"


def _index(facts):
    pred, succ = defaultdict(set), defaultdict(set)
    for p, q in facts.edges:
        pred[q].add(p)
        succ[p].add(q)
    written = {a for (_, store), at in facts.accesses.items() if store for a in at}
    return pred, succ, written


def _pointers(facts, mem, cells, pred, succ, written):
    for pc in sorted(facts.executed):
        if mem[pc] not in _INDEXED:
            continue
        path = _chain(pc, facts, mem, pred, written, 5)
        pair = path and _pair(path, facts, mem)
        if not pair:
            continue
        low, high, sink = pair
        lo, ix = _offsets(facts, mem, low)
        hi, upper = _offsets(facts, mem, high)
        if not ix or ix != upper or min(ix) < 0 or max(ix) > 255:
            continue
        lows, highs = {lo + i for i in ix}, {hi + i for i in ix}
        if lows & highs or not (lows | highs) <= cells or (lows | highs) & written:
            continue
        use = path[-1]
        words = {mem[lo + i] | mem[hi + i] << 8 for i in ix}
        if sink in ("RTS", "JMP"):
            targets = {(w + (RETURN_BIAS if sink == "RTS" else 0)) & 65535 for w in words}
            if targets != succ[use] or not targets <= facts.executed:
                continue
        else:
            actual = facts.accesses.get((use, mem[use] == _WRITE), ())
            if not actual or not all(any(((a - w) & 65535) < 256 for w in words) for a in actual):
                continue
        for i in sorted(ix):
            yield lo + i, hi + i, sink, use


def rows(facts, image, volatile=(), state=None, *, copied=()):
    """Dejennings extents for accessed RAM. Each name gives the observed use.

    A video role describes the supplied snapshot. Only observed control targets
    may seed descent. Split data pointers stay bytes. Hide copied destinations
    (half-open ranges) unless they have an observed display role.
    """
    mem = bytes(image)
    plain = observed(facts, mem, volatile)
    if not plain:
        return []
    cells = {a for r in plain for a in range(r["start"], r["end"])}
    labels = defaultdict(set)
    pred, succ, written = _index(facts)
    if state is not None:
        for a, end, role, text in snapshot(mem, state):
            if text:
                for source, why in _text(facts, mem, cells, a, pred, written):
                    labels[source].add(why)
            for p in range(a, end):
                if p in cells:
                    labels[p].add(role)
    if copied:
        destinations = mask(copied, size=65536)
        cells = {p for p in cells if p in labels or not destinations[p]}
    words = {}
    for lo, hi, sink, use in _pointers(facts, mem, cells, pred, succ, written):
        why = f"{sink} at ${use:04X}"
        if hi == lo + 1 and lo not in labels and hi not in labels:
            words[lo] = {"RTS": "rts", "JMP": "code"}.get(sink, "words")
            labels[lo].add(f"pointer word for {why}")
            labels[hi].update(labels[lo])
        else:
            labels[lo].add(f"pointer low (high ${hi:04X}) for {why}")
            labels[hi].add(f"pointer high (low ${lo:04X}) for {why}")
    out = []
    for row in plain:
        for p in range(row["start"], row["end"]):
            if p not in cells or p - 1 in words:
                continue
            kind = words.get(p, "bytes")
            stride = 2 if p in words else 1
            name = "observed data"
            if p in labels:
                name += " (" + ", ".join(sorted(labels[p])) + ")"
            join = stride == 2 or p != row["start"]
            if (
                out
                and out[-1]["end"] == p
                and out[-1]["kind"] == kind
                and out[-1]["name"] == name
                and join
            ):
                out[-1]["end"] += stride
            else:
                out.append(
                    dict(
                        row,
                        start=p,
                        end=p + stride,
                        stride=stride,
                        kind=kind,
                        name=name,
                    )
                )
    return out

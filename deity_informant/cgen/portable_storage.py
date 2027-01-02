"""Proven address components and compact storage for indexed byte lanes."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np
from deity_informant_analysis import masks
from networkx.utils import UnionFind

from . import arithmetic, regions
from .func import held_runs, is_write


def rmw_targets(f, op):
    """The immediate write-back of a read-modify-write uses the same bus address."""
    if op.name != "memref.load" or not op.pc:
        return None
    block, i = f.where[id(op)]
    if i + 1 == len(block.ops):
        return None
    write = block.ops[i + 1]
    if (
        write.pc == op.pc
        and write.name == "func.call"
        and write.prop("callee") == "@io_write"
        and write.args == [f.address(op), op.res[0]]
    ):
        return f.mod.io_set(f, write)
    return None


def narrow(mod, f, op, runs):
    """Intersect each instance's address expression with its certified reach."""
    spans = f.kivs(f.address(op))
    if spans:
        pieces = regions.union([(int(a), int(b) + 1) for a, b in spans])
        if len(pieces) > 1:
            runs = (
                regions.union(
                    [(max(a, c), min(b, d)) for a, b in runs for c, d in pieces if a < d and c < b]
                )
                or runs
            )
    # A sparse indexed access can have a strict subset of its candidate
    # points certified. Per-copy instruction fetches have no such bus facts.
    if all(b == a + 1 for a, b in runs) and (len(runs) == 1 or spans or not f.byte_index(op)):
        return runs
    # Bus facts include accesses outside declared table extents. A separate
    # instruction operand fetch has no corresponding data access.
    store = is_write(op)
    # A widened pointer plus an index is the data access of an indirect
    # read. Its zero-page pointer loads have distinct certified bus slots.
    add = f.defining(f.address(op), "arith.addi") if not store and mod.proof.slots else None
    indirect = add and any(arithmetic.joined_bytes(f, arg) for arg in add.args)

    def targets(pc):
        points = mod.path_accesses.get((pc, store), ())
        if not indirect or not mod.access.indirect(pc):
            return points
        last = mod.access.last_slots(mod.proof).get((pc, False), -1)
        if last < 0:
            return points
        slots = [mod.proof.slots.get((pc, False, i)) for i in range(last + 1)]
        if not all(slots) or set(points) != set().union(*slots):
            return points
        data = [
            s
            for i, s in enumerate(slots)
            if mod.access.slot(pc, i) not in ("pointer-low", "pointer-high")
        ]
        return set().union(*data) if data else points

    edges = [n for run in runs for n in run]
    at = {
        a
        for q, (lo, hi) in mod.copy_ivs(f, op)
        for a in targets(q)
        if lo <= a <= hi and bisect_right(edges, a) % 2
    }
    if not at:
        return runs
    return [(a, b + 1) for a, b in held_runs(sorted(at))]


_REASONS = ("family", "indexed", "pointer", "unknown")


def _operand_reason(fn, op, mixed):
    if op in mixed or op.name == "func.call":
        return "unknown"
    if fn.const_of(fn.address(op)) is not None:
        return "family"
    return "indexed" if fn.byte_index(op) else "pointer"


def operand_counts(mod, intervals, mixed):
    """Partition mutable instruction operands by their final storage.

    Intersect remaining operands with the operation runs before any padding.
    Multiple users of one byte contribute only the most general access.
    """
    return cell_counts(mod, intervals, mixed, mod.operand_cells)


def cell_counts(mod, intervals, mixed, mask):
    """Count each byte in a mask once across overlapping operation ranges."""
    cells = set(np.flatnonzero(mask).tolist())
    scalars = cells.intersection(mod.scalars.values())
    fields = cells.intersection(a for points in mod.fields.values() for a in points)
    remaining = sorted(cells - scalars - fields)
    reasons = {}
    if remaining:
        for fn in mod.funcs:
            for op in fn.walk():
                for lo, hi in intervals.get(op, ()):
                    start = bisect_left(remaining, lo)
                    if start == len(remaining) or remaining[start] >= hi:
                        continue
                    reason = _operand_reason(fn, op, mixed)
                    for addr in remaining[start : bisect_left(remaining, hi, start)]:
                        reasons[addr] = max(reasons.get(addr, reason), reason, key=_REASONS.index)
    return {
        "scalars": len(scalars),
        "fields": len(fields),
        "unread": len(remaining) - len(reasons),
        "bytes": dict(sorted(Counter(reasons.values()).items())),
        "unlifted": len(reasons),
    }


def _pointer_span(mem, hull, *, whole=False):
    """Does a pointer hull identify loaded data or a copy below the next device?"""
    if hull is None:
        return False
    lo, hi = hull[:2]
    begin, end = mem.loaded
    devices = np.flatnonzero(mem.vol[end:])
    limit = end + int(devices[0]) if devices.size else len(mem.vol)
    past = max([end, *(b for a, b in mem.written if end <= a <= hi and b <= limit)])
    if whole and not begin <= lo <= hi < past:
        return False
    lo, stop = max(lo, begin), min(hi + 1, past)
    data = stop if whole else min(stop, end)
    return lo < data and not mem.code[lo:data].all() and not mem.vol[lo:stop].any()


def _unknown_pointer(mod, f, op):
    """Certified runs outside a program-backed pointer span need individual bounds."""
    backed = _pointer_span(mod.mem, mod.reach_of(f, op)) or _pointer_span(
        mod.mem, mod.reach_of(f, op, "proven"), whole=True
    )
    seen = mod.proven_set(f, op)
    if not seen:
        return not backed
    if backed and any(
        a <= seen[0] <= seen[-1] < b for a, b in regions.union([mod.mem.loaded, *mod.mem.written])
    ):
        return False
    return any(b - a >= regions.BOUNDED for a, b in held_runs(seen))


def unknown_access(mod):
    """Whether any surviving memory access lacks a bounded span or known extent.

    BOUNDED limits individual unstructured accesses. An identified data block,
    address set or array can cover many such spans.
    """
    wide = {
        op for op, runs in mod.intervals.items() if any(b - a > regions.BOUNDED for a, b in runs)
    }
    if not wide:
        return False
    for f in mod.funcs:
        for op in f.walk():
            if op not in wide or op.prop("callee") == "@codechk":
                continue
            kind, _, _ = mod.extent(f, op, f.addr_iv(op), f.kivs(f.address(op)))
            if kind == "any" or (kind == "pointer" and _unknown_pointer(mod, f, op)):
                return True
    return False


def partition_operands(mod, intervals, mixed):
    """Share directly used operands with certified accesses that also reach data.

    Every alias needs exact RAM targets. Keep reads of pure operand arrays
    together and leave a default target for each dispatched access.
    """
    if mod.proof is None or not mod.operand_cells.any():
        return {}, intervals
    direct = {
        runs[0][0]: op
        for op, runs in intervals.items()
        if len(runs) == 1 and runs[0][1] == runs[0][0] + 1 and mod.operand_cells[runs[0][0]]
    }
    cells = sorted(direct)
    if not cells:
        return {}, intervals
    aliases, blocked = {}, set()
    for f in mod.funcs:
        for op in f.walk():
            runs = intervals.get(op)
            if not runs or (len(runs) == 1 and runs[0][1] == runs[0][0] + 1):
                continue
            candidates = [
                a for lo, hi in runs for a in cells[bisect_left(cells, lo) : bisect_left(cells, hi)]
            ]
            if not candidates:
                continue
            if (is_write(op) or op.name == "memref.load") and op not in mixed:
                targets = mod.run_reads(f, op) if op.name == "memref.load" else mod.certified(f, op)
                if targets:
                    ram = [a for a in targets if not mod.mem.io[a]]
                    if ram == [a for lo, hi in runs for a in range(lo, hi)] and (
                        (is_write(op) and ram == candidates) or not mod.operand_cells[ram].all()
                    ):
                        aliases[op] = candidates
                        continue
            blocked.update(candidates)
    parts, main = {}, intervals.copy() if aliases else intervals
    for op, candidates in aliases.items():
        selected = [a for a in candidates if a not in blocked]
        if len(selected) == sum(hi - lo for lo, hi in intervals[op]):
            selected.pop()
        if selected:
            parts[op] = tuple(direct[a] for a in selected)
            keep = set(selected)
            points = [a for lo, hi in intervals[op] for a in range(lo, hi) if a not in keep]
            main[op] = [(lo, hi + 1) for lo, hi in held_runs(points)]
    return parts, main


def certified_points(mod, intervals, mixed):
    """Classify exact accesses as indirect or direct, omitting unproven targets."""
    certified = {}
    if mod.proof is not None:
        for f in mod.funcs:
            for op in f.walk():
                runs = intervals.get(op)
                if not runs or op in mixed or op.name == "func.call":
                    continue
                if f.const_of(f.address(op)) is not None:
                    certified[op] = False
                elif (
                    len(runs) > 1
                    and f.kparam is not None
                    and all(hi == lo + 1 and mod.operand_cells[lo] for lo, hi in runs)
                    and (values := f.kvec(f.address(op))) is not None
                    and np.array_equal(np.unique(values), [lo for lo, _ in runs])
                ):
                    certified[op] = True
                elif len(runs) > 1 and mod.certified(f, op) == [
                    a for lo, hi in runs for a in range(lo, hi)
                ]:
                    certified[op] = not f.byte_index(op)
    return certified


def components(accesses, stable, operands=None, certified=None):
    """Join accesses iff they overlap, transitively. Adjacent runs remain independent."""
    roots = UnionFind(accesses)
    owner, end = None, -1
    rows = [(a, b, i, o) for i, (o, runs) in enumerate(accesses.items()) for a, b in runs]
    for a, b, _, op in sorted(rows):
        if a < end:
            roots.union(owner, op)
        if b > end:
            owner, end = op, b
    groups = defaultdict(list)
    for op in accesses:
        groups[roots[op]].append(op)
    # Without a compact index, share each dense hull instead of copying it
    # into every disjoint field reached by an interleaved stream.
    result, dense = [], []
    for ops in groups.values():
        runs = regions.union([r for op in ops for r in accesses[op]])
        # A fixed writable byte in a hole of an unrelated stream owns its storage.
        # All accesses aliasing it have already been united.
        low = runs[0][0]
        scalar = (
            operands is not None
            and runs[-1][1] == low + 1
            and (operands[low] or any(op in (certified or ()) and is_write(op) for op in ops))
        )
        layout = lane(runs)
        (result if scalar or layout else dense).append((runs, ops, layout))
    for hull in _hulls(dense):
        result.extend(_compact(hull, certified))
    if stable:
        order = {o: i for i, o in enumerate(accesses)}
        return sorted(result, key=lambda row: min(map(order.__getitem__, row[1])))
    return sorted(result, key=lambda row: row[0][0])


def _clusters(spans, extents):
    """The joined ``(low, end)`` spans of overlapping ``spans`` and the ``extents`` they touch."""
    clusters = []
    for a, b, used in sorted([*((*s, True) for s in spans), *((*e, False) for e in extents)]):
        if clusters and a < clusters[-1][1]:
            clusters[-1][1] = max(b, clusters[-1][1])
            clusters[-1][2] |= used
        else:
            clusters.append([a, b, used])
    return [(a, b) for a, b, used in clusters if used]


def tables(mod):
    """The ``(low, end)`` extents of the layout's objects and of each table read by pointer.

    Every access through one pointer value is to the same table, whichever instruction
    makes it, so the table spans all their bytes. Instructions inside an extent are not part
    of its table.
    """
    if (layout := mod.extents) is None:
        return []
    found = [(o["start"], o["end"]) for o in layout.objects]
    pointed = defaultdict(set)
    for (pc, _, _), pairs in layout.P.bases.items():
        if pc in layout.P.insn and layout.P.insn[pc].indirect == "post":
            for base, index in pairs:
                if not layout.P.excluded(at := (base + index) % layout.P.size):
                    pointed[base].add(at)
    found += sorted((min(at), max(at) + 1) for at in pointed.values())
    return [(lo + a, lo + a + n) for lo, end in found for a, n in masks.runs(~mod.insn[lo:end])]


def placed(groups, extents, operands=None, code=None):
    """Keep tables where the program has them, as ``(low, end, runs, ops, lane)`` rows.

    Flat storage covers the whole of every table it touches, and the variables there stay
    in place inside it, as do the fields of interleaved records. An instruction operand
    belongs to its code, and bytes with instructions (``code``) between them stay a lane.
    """
    spans = [(runs[0][0], runs[-1][1]) for runs, _, _ in groups]
    flat = [
        b > a + 1 and (not layout or code is not None and not code[a:b].any())
        for (a, b), (_, _, layout) in zip(spans, groups, strict=True)
    ]
    clusters = _clusters([span for span, whole in zip(spans, flat, strict=True) if whole], extents)
    starts = [a for a, _ in clusters]
    rows = {}
    for i, ((a, b), (runs, ops, layout)) in enumerate(zip(spans, groups, strict=True)):
        home = bisect_right(starts, a) - 1
        operand = not flat[i] and operands is not None and operands[a]
        if home < 0 or b > clusters[home][1] or operand:
            rows[i, None] = a, b, runs, ops, layout
        else:
            row = rows.setdefault((None, home), (*clusters[home], [], [], None))
            row[2].extend(runs)
            row[3].extend(ops)
    return [(a, b, regions.union(runs), ops, layout) for a, b, runs, ops, layout in rows.values()]


def _hulls(groups):
    """Partition disjoint access sets by overlapping physical spans."""
    current, end = [], -1
    for group in sorted(groups, key=lambda row: row[0][0]):
        runs = group[0]
        if runs[0][0] >= end and current:
            yield current
            current = []
        current.append(group)
        end = max(end, runs[-1][1])
    if current:
        yield current


def _merge(hull):
    runs = regions.union([r for intervals, _, _ in hull for r in intervals])
    return runs, [op for _, group, _ in hull for op in group], lane(runs)


def _compact(hull, certified):
    """Charge packed data, all rank tables and the remaining dense objects."""
    whole = _merge(hull)
    if whole[2]:
        return [whole]
    packed, remaining = [], []
    for runs, ops, _ in hull:
        exact = certified and all(op in certified for op in ops)
        if exact and any(map(certified.get, ops)) and (layout := sparse(runs)):
            packed.append((runs, ops, layout))
        else:
            remaining.append((runs, ops, None))
    if not packed:
        return [whole]
    dense = [_merge(row) for row in _hulls(remaining)]
    cost = sum(runs[-1][1] - runs[0][0] for runs, _, _ in dense)
    cost += sum(
        obj.count + len(obj.pages) + len(obj.lookup) * (1 if obj.count <= 256 else 2)
        for _, _, obj in packed
    )
    runs = whole[0]
    return dense + packed if cost < runs[-1][1] - runs[0][0] else [whole]


@dataclass(frozen=True)
class Lane:
    """A compact sequence of reachable bytes, indexed by rank."""

    step: int
    count: int
    points: tuple = ()
    reduction: tuple = ()
    lookup: tuple = ()
    pages: tuple = ()

    def rank(self, address, low):
        return self.points.index(address) if self.points else (address - low) // self.step

    def projection(self, vector, low):
        """Rank every address, rejecting instances outside the proven lane."""
        if self.points:
            ranks = np.searchsorted(self.points, vector)
            if np.any(ranks >= self.count) or not np.array_equal(
                np.take(self.points, ranks), vector
            ):
                return None
            return ranks
        ranks, rest = np.divmod(vector - low, self.step)
        return None if rest.any() or (ranks < 0).any() or (ranks >= self.count).any() else ranks

    def width(self):
        """Smallest supported width retaining every bit consumed by rank conversion."""
        limit = self.points[-1] - self.points[0] if self.points else (self.count - 1) * self.step
        for action, n in self.operations():
            if action == "addi":
                limit += n
        return "i8" if limit < 256 else "i16"

    def operations(self):
        """Shift the address into its row, using exact modular division when necessary."""
        if self.reduction:
            yield from self.reduction
            return
        width = 1 << (self.count - 1).bit_length()
        if self.step % width == 1:
            yield "andi", width - 1
            return
        shift = (self.step - 1).bit_length()
        bias = (self.count - 1) * ((1 << shift) - self.step)
        if bias < (1 << shift) and (self.count - 1) << shift < 65536:
            if bias:
                yield "addi", bias
            yield "shrui", shift
            return
        # Strip powers of two, then undo the odd multiplier modulo the rank width.
        shift = (self.step & -self.step).bit_length() - 1
        if shift:
            yield "shrui", shift
        inverse = pow(self.step >> shift, -1, width)
        if inverse != 1:
            yield "muli", inverse
        yield "andi", width - 1


def lane(runs):
    """Recognize an isolated strided field without filling neighboring fields with padding."""
    if len(runs) < 2 or any(a + 1 != b for a, b in runs):
        return None
    step = runs[1][0] - runs[0][0]
    if all(a == runs[0][0] + step * i for i, (a, _) in enumerate(runs)):
        return Lane(step, len(runs))
    # A single affine shift also covers unequal spacing if every point
    # falls into its own consecutive bin for the same bias.
    points = tuple(a for a, _ in runs)
    span = points[-1] - points[0]
    shift = (span // len(points)).bit_length()
    bias = max((i << shift) - (a - points[0]) for i, a in enumerate(points))
    if bias + span < 65536 and all(
        (a - points[0] + bias) >> shift == i for i, a in enumerate(points)
    ):
        return Lane(0, len(points), points, (("addi", bias), ("shrui", shift)))
    return None


def sparse(runs):
    """Compress isolated point accesses by an injective low-bit projection."""
    if len(runs) < 2:
        return None
    points = tuple(a for lo, hi in runs for a in range(lo, hi))
    offsets = np.array(points) - points[0]
    common = int(np.bitwise_or.reduce(offsets))
    shift = (common & -common).bit_length() - 1
    offsets >>= shift

    # Injectivity is monotone in the mask width. The complete key is unique.
    def injective(bits):
        return np.unique(offsets & ((1 << bits) - 1)).size == len(points)

    bits = bisect_left(
        range(common.bit_length() - shift), True, lo=(len(points) - 1).bit_length(), key=injective
    )
    mask = (1 << bits) - 1
    if mask >= points[-1] - points[0]:
        return None
    keys, size, pages = offsets & mask, mask + 1, ()
    if size > 256:
        used, inverse = np.unique(keys >> 8, return_inverse=True)
        if len(used) < size >> 8:
            directory = np.zeros(size >> 8, dtype=np.uint8)
            directory[used] = np.arange(len(used))
            pages = tuple(directory.tolist())
            keys = (inverse << 8) | (keys & 255)
            size = len(used) << 8
    lookup = np.zeros(size, dtype=np.int64)
    lookup[keys] = np.arange(len(points))
    reduction = (("shrui", shift), ("andi", mask))
    return Lane(0, len(points), points, reduction, tuple(lookup.tolist()), pages)


def windows(mod, addresses, objects):
    """Find per-state windows of immutable RAM with one common physical array size."""
    if mod.proof is None or len(mod.proof.states) < 2:
        return {}
    rows = mod.proof.states
    reads = [{a for (_, write), at in row.items() if not write for a in at} for row in rows]
    found = {}
    for obj, ops in objects.items():
        if obj.writable or obj.lane or obj.high - obj.low <= 2:
            continue
        if any(op.name != "memref.load" for op in ops) or mod.insn[obj.low : obj.high + 1].any():
            continue
        reached = {a for op in ops for lo, stop in addresses[op] for a in range(lo, stop)}
        needed = [reached.intersection(row) for row in reads]
        if reached != set.union(*needed):
            continue
        ranges = tuple((min(row), max(row)) if row else (obj.low, obj.low - 1) for row in needed)
        length = max(high - low + 1 for low, high in ranges)
        if length + 2 < max(reached) - min(reached) + 1:
            found[obj] = ranges
    return found


def selector(f, op, obj, intervals):
    """Recover a field rank directly from two immutable byte tables of pointers."""
    pair = arithmetic.joined_bytes(f, f.address(op))
    if not pair:
        return None
    parts = []
    for value in pair:
        load = f.defining(value, "memref.load")
        if load not in intervals or not (indexed := f.byte_index(load)):
            return None
        base, index = indexed
        runs = intervals[load]
        if not runs or any(lo < base or hi > base + obj.size for lo, hi in runs):
            return None
        span = np.concatenate([np.arange(lo, hi) for lo, hi in runs])
        if (
            not f.mod.mem.constant[span].all()
            or f.mod.mem.vol[span].any()
            or f.mod.live[span].any()
        ):
            return None
        parts.append((index, span - base, f.mod.starts[:, span].astype(np.int64)))
    high, ranks, pages = parts[0]
    low, other, offsets = parts[1]
    if high != low or not np.array_equal(ranks, other):
        return None
    projected = obj.lane.projection((pages << 8) | offsets, obj.low)
    if projected is None or not (projected == ranks).all():
        return None
    return high


def induction(f, op, obj):
    """Whether a byte selector iterates aligned copies of one operand field."""
    pair = f.byte_index(op)
    if not pair or pair[0] != obj.low or not obj.lane.step:
        return False
    index, starts, steps = pair[1], False, False
    offsets = range(0, obj.high - obj.low + 1, obj.lane.step)
    if f.private:
        for i, (name, _) in enumerate(f.blocks[0].args):
            if index == name:
                sites = f.mod.sites[f.name]
                return bool(sites) and all(
                    (k := caller.const_of(call.args[i])) is not None and (k & 255) in offsets
                    for caller, call in sites
                )
    for branch, pos, _ in f.arg_src.get(index, ()):
        src = branch.args[pos]
        if (k := f.const_of(src)) is not None:
            if (k & 255) not in offsets:
                return False
            starts = True
        else:
            amount, var = f.split(src)
            if var != index or amount not in (obj.lane.step, 256 - obj.lane.step):
                return False
            steps = True
    return starts and steps


def padding(obj, ops, intervals, row=False, isolated=()):
    """Certified unreachable elements of immutable arrays or interleaved rows."""
    if obj.lane or any(op.name not in ("memref.load", "memref.store") for op in ops):
        return ()
    if obj.writable and not row:
        first = bisect_right(isolated, obj.low)
        return tuple((a, a) for a in isolated[first : bisect_left(isolated, obj.high, first)])
    runs = regions.union([r for op in ops for r in intervals[op]])
    edges = [(obj.low, obj.low), *runs, (obj.high + 1, obj.high + 1)]
    return tuple((end, start - 1) for (_, end), (start, _) in zip(edges, edges[1:]) if end < start)


def contained(objects):
    """Reuse dense immutable storage for packed read-only lanes it already spans."""
    dense = sorted((o.low, o.high, o) for o in objects if not o.lane and not o.writable)
    starts = [lo for lo, _, _ in dense]
    for obj in objects:
        if obj.lane and not obj.writable:
            i = bisect_right(starts, obj.low) - 1
            if i >= 0 and obj.high <= dense[i][1]:
                yield obj, dense[i][2]


def row_groups(objects):
    """Interleaved rows, including an adjacent final group with missing interior columns."""
    fields = sorted(objects, key=lambda obj: obj.low)
    start, previous = 0, None
    while start < len(fields):
        first = fields[start]
        end, stop = first.high, start + 1
        while stop < len(fields) and fields[stop].low <= end:
            end = max(end, fields[stop].high)
            stop += 1
        row = fields[start:stop]
        start = stop
        lane_ = first.lane
        if (
            lane_
            and lane_.step
            and row[-1].low == first.low + lane_.step - 1
            and all(o.lane == lane_ for o in row)
        ):
            if len(row) == lane_.step:
                yield row
                previous = (end + 1, lane_)
                continue
            if previous == (first.low, lane_):
                yield row
        previous = None


def offset_sources(f, value, intervals, storage):
    """Finite sources of a byte forwarded through joins and private function arguments."""
    todo, seen, values = [(f, value)], set(), set()
    while todo:
        owner, v = todo.pop()
        if (owner.name, v) in seen:
            continue
        seen.add((owner.name, v))
        if (k := owner.const_of(v)) is not None:
            values.add(k & 255)
        elif incoming := owner.arg_src.get(v):
            todo.extend((owner, term.args[pos]) for term, pos, _ in incoming)
        elif (vector := owner.kvec(v)) is not None:
            values.update(map(int, vector))
        elif load := owner.defining(v, "memref.load"):
            runs = intervals.get(load)
            if not runs or load not in storage or storage[load].writable:
                return None
            mod = owner.mod
            for lo, hi in runs:
                span = slice(lo, hi)
                if mod.mem.vol[span].any() or mod.live[span].any():
                    return None
                values.update(np.unique(mod.starts[:, span]).tolist())
        elif owner.private and owner.arg_block.get(v) is owner.blocks[0]:
            i = next(i for i, (arg, _) in enumerate(owner.blocks[0].args) if v == arg)
            sites = owner.mod.sites[owner.name]
            if not sites:
                return None
            todo.extend((caller, call.args[i]) for caller, call in sites)
        else:
            return None
    return values


def field_indices(f, storage, mixed, intervals):
    """Select shared ranks only for isolated fields with a proved offset on every access."""
    offsets, uses, required = {}, defaultdict(list), set()
    for op in f.walk():
        obj = storage.get(op)
        if not obj or not obj.lane or not obj.lane.step or op in mixed or obj.lane.width() != "i8":
            continue
        pair = f.byte_index(op)
        if not pair or pair[0] != obj.low or pair[1] not in f.arg_block:
            continue
        points = range(obj.low, obj.high + 1, obj.lane.step)
        if not intervals.get(op) or any(b != a + 1 or a not in points for a, b in intervals[op]):
            continue
        key = pair[1], obj.lane
        uses[key].append(op)
        if obj.writable and f.mod.operand_cells[obj.low : obj.high + 1 : obj.lane.step].all():
            required.add(key)
    for (value, layout), ops in uses.items():
        if (value, layout) not in required:
            continue
        if value not in offsets:
            offsets[value] = offset_sources(f, value, intervals, storage)
        origins = offsets[value]
        if not origins:
            continue
        reached = {a - storage[o].low for o in ops for a, _ in intervals[o]}
        if not reached <= origins:
            continue
        yield value, layout, ops

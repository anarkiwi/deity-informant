"""Recover device-facing views and co-indexed record layouts from SSA evidence."""

from collections import Counter, defaultdict

from . import portable_roles, portable_shifts


def _loads(fn, value):
    """Loads reaching a field, allowing alternatives, width conversions and bit masks."""
    pending, seen = [value], set()
    while pending:
        for arg in portable_roles.alternatives(fn, pending.pop()):
            if arg in seen:
                continue
            seen.add(arg)
            op = fn.defs.get(arg)
            if not op:
                continue
            if op.name == "memref.load":
                yield op
            elif op.name in ("arith.extui", "arith.trunci", "arith.andi"):
                pending.extend(op.args)


def _prefix(names):
    """Common components of a set of register names."""
    result = []
    for parts in zip(*(s.split("_") for s in names)):
        if len(set(parts)) != 1:
            break
        result.append(parts[0])
    return "_".join(result)


def destinations(mod, program, targets):
    """Associate storage with a canonical output field or a bank-relative offset."""
    data, offsets = defaultdict(set), defaultdict(set)
    if program.names:
        for fn in mod.funcs:
            for op in fn.walk():
                if op.prop("callee") != "@io_write" or op.prop("di.bus"):
                    continue
                base, selector = fn.split(op.args[0])
                reg = program.names(base)
                if not reg or reg.addr != base:
                    continue
                at = targets(fn, op)
                if not at or any(
                    not (r := program.names(a)) or r.addr != a or r.name != reg.name for a in at
                ):
                    continue
                for load in _loads(fn, op.args[1]):
                    data[load].add(reg.name.lower())
                if selector is not None:
                    for load in _loads(fn, selector):
                        offsets[load].add(reg.name.lower())
    return data, offsets


def _masked(fn, value):
    """Disjoint constant masks identify independently accessed parts of a byte."""
    masks = set()
    for op in fn.users.get(value, ()):
        if op.name == "arith.andi":
            for arg in op.args:
                bits = fn.const_of(arg)
                if bits is not None and 0 < bits & 255 < 255:
                    masks.add(bits & 255)
    if len(masks) < 2:
        return None
    union = 0
    for bits in masks:
        if bits & union:
            return None
        union |= bits
    if all(m.bit_count() == 1 for m in masks):
        return "flags"
    return "packed_bits"


def _layout(obj, refs, labels, layout):
    """Require one stride and a connected cover of its fields by shared selectors."""
    stride = None
    groups = defaultdict(set)
    for fn, op in refs:
        pair = fn.byte_index(op)
        if pair is None:
            return None
        base, index = pair
        shift = fn.defining(index, "arith.shli")
        bits = fn.const_of(shift.args[1]) if shift else None
        if bits is None or not 0 < bits < 8:
            return None
        if stride is None:
            stride = 1 << bits
        field = base - obj.low
        if (1 << bits) != stride or not 0 <= field < stride:
            return None
        groups[fn, index].add(field)
    if not stride or obj.size <= stride or obj.size % stride:
        return None
    fields = set(groups.popitem()[1])
    while groups:
        linked = [key for key, parts in groups.items() if parts & fields]
        if not linked:
            return None
        for key in linked:
            fields.update(groups.pop(key))
    if len(fields) != stride:
        return None
    names = [labels.get((obj.name, i)) for i in range(stride)]
    counts = Counter(names)
    names = [n if n and counts[n] == 1 else f"byte_{i}" for i, n in enumerate(names)]
    if layout is not None:
        if obj.name in layout.storage.values():
            return None
        for field in range(stride):
            base = obj.low + field
            if name := layout.view(base, range(base, obj.high + 1, stride), stride=stride):
                names[field] = name
    return f"records_{obj.low:04x}", tuple(names)


def recover(mod, accesses, sources, layout=None):
    data, offsets = sources
    grouped = defaultdict(list)
    values, indices, roles = defaultdict(set), defaultdict(set), defaultdict(set)
    for fn, rows in accesses.items():
        counts = {
            arg
            for count in portable_shifts.counts(fn)
            for arg in portable_roles.alternatives(fn, count)
        }
        for op, _ in rows:
            obj = mod.storage[op]
            if obj.lane or obj.origins:
                continue
            if obj.name in mod.group_state:
                grouped[obj].append((fn, op))
            pair = fn.byte_index(op)
            if not pair and obj.size != 1:
                continue
            key = (obj.name, pair[0] - obj.low if pair else 0)
            values[key].update(data.get(op, ()))
            indices[key].update(offsets.get(op, ()))
            if op.name == "memref.load" and obj.name in mod.group_state and pair:
                value = op.res[0]
                if value in counts:
                    roles[key].add("shift_count")
                elif role := _masked(fn, value):
                    roles[key].add(role)
    labels = {key: next(iter(names)) for key, names in values.items() if len(names) == 1}
    for key, names in indices.items():
        if names and not values[key] and (prefix := _prefix(names)):
            labels[key] = prefix + "_offset"
    fields = labels.copy()
    for key, names in roles.items():
        if len(names) == 1:
            fields.setdefault(key, next(iter(names)))
    records = {}
    for obj, refs in grouped.items():
        if record := _layout(obj, refs, fields, layout):
            records[obj.name] = record
    return labels, records

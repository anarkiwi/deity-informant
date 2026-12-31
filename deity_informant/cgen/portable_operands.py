"""Name memory contributors from device, storage, word and instruction evidence."""

from collections import defaultdict
from functools import reduce
from operator import or_

from . import arithmetic, portable_calls

_INPUT = {
    "arith.addi": "addend",
    "arith.ori": "bits",
    "arith.andi": "mask_input",
    "arith.xori": "xor_input",
}
_WORD = ("word_hi", "word_lo")


def _inputs(fn, value, role):
    """Keep source positions distinct from the operation consuming the joined word."""
    op = fn.defs[value]
    if op.name == "arith.select":
        yield from ((x, role) for x in op.args[1:])
    elif op.name in arithmetic.CASTS:
        yield op.args[0], role
    elif pair := arithmetic.joined_bytes(fn, value):
        yield from zip(pair, _WORD)
    elif op.name == "arith.subi":
        yield from zip(op.args, ("minuend", "subtrahend"))
    elif op.name in _INPUT:
        kind = _INPUT[op.name]
        if kind in ("bits", "mask_input") and role not in ("source", "bits", "mask_input"):
            kind = "or_input" if kind == "bits" else "and_input"
        yield from ((x, kind) for x in op.args)


def _device(names, addresses):
    """Physical byte and logical register shared by every certified destination."""
    regs = [names(a) for a in addresses] if names else []
    if not regs or any(not r or r.addr != a for r, a in zip(regs, addresses)):
        return None, None, ()
    physical = {r.name.lower() for r in regs}
    words = {r.part.name.lower() if r.part else None for r in regs}
    return (
        physical.pop() if len(physical) == 1 else None,
        words.pop() if len(words) == 1 else None,
        regs[0].fields if all(r.fields == regs[0].fields for r in regs) else (),
    )


def _sinks(fn, names, targets):
    """Use exact device identities and known destination roles of memory copies."""
    for op in fn.walk():
        if op.prop("callee") == "@io_write" and not op.prop("di.bus"):
            yield op.args[1], _device(names, targets(fn, op)), None
        elif op.name == "memref.store" and (obj := fn.mod.storage.get(op)):
            base = 0
            if obj.size != 1 and not obj.lane:
                if not (pair := fn.byte_index(op)):
                    yield op.args[0], None, op
                    continue
                base = pair[0] - obj.low
            yield op.args[0], None, (obj.name, base)
        elif op.name == "arith.ori" and arithmetic.joined_bytes(fn, op.res[0]):
            yield op.res[0], None, None


def _binding(roles):
    """Retain every variant when the same storage has several instruction uses."""
    uses = defaultdict(set)
    for instruction, role in roles:
        uses[role].add(instruction)
    return "_or_".join("_".join((*sorted(names), role)) for role, names in sorted(uses.items()))


def _label(sinks, points, fetches):
    if len(sinks) != 1:
        names = {name for name, _ in sinks}
        if len(names) != 1 or None in names:
            return None
        name = names.pop()
        roles = {role for _, role in sinks}
        if roles == {"addend", "subtrahend"}:
            return f"{name}_delta"
        if roles == {"addend", "minuend"}:
            return f"{name}_base"
        if not roles.isdisjoint(_WORD):
            return None
        return f"{name}_input"
    name, role = next(iter(sinks))
    if role in _WORD:
        return f"{name}_{role}" if name else role
    if not name:
        return None
    if role == "field":
        return f"{name}_bits"
    if role == "bits" and all(fetches.get(a) for a in points):
        mask = reduce(or_, (int(v) for a in points for v in fetches[a]))
        if mask and not mask & 0xF0:
            role = "low_bits"
        elif mask and not mask & 0x0F:
            role = "high_bits"
    return f"{name}_{role}"


def _values(mod, cells):
    """Use all certified RAM values, or fetch-only values for instruction bytes."""
    values = {a: v for a, v in (mod.paths.fetches or {}).items() if a in cells}
    for (_, write), addresses in mod.paths.accesses.items():
        if not write:
            for a in addresses:
                values.pop(a, None)
    ram = mod.paths.cells or {}
    values.update((a, ram[a]) for a in cells if not mod.instruction_cells[a] and a in ram)
    return values


def _output(device, role, points, values):
    byte, word, fields = device
    if role in _WORD:
        return word, role
    if (
        byte
        and fields
        and role in ("bits", "source", "mask_input")
        and all(values.get(a) for a in points)
    ):
        bits = reduce(or_, (int(v) for a in points for v in values[a]))
        for field, mask in fields:
            if bits and not bits & ~mask:
                return field.lower(), "field"
    return byte, role


def _dependencies(mod, names, targets, candidates):
    """Collect exact storage edges and the leaves of every device write or word join."""
    trace = portable_calls.Contributors(mod, _inputs)
    outputs, stores, words = defaultdict(set), defaultdict(set), defaultdict(set)
    for fn in mod.funcs:
        for value, device, dest in _sinks(fn, names, targets):
            for load, role in trace(fn, value):
                obj = mod.storage.get(load)
                if not obj or (key := (obj.name, 0)) not in candidates:
                    continue
                if device:
                    outputs[key].add((device, role))
                elif dest:
                    if key != dest:
                        stores[key].add((dest, role))
                elif role in _WORD:
                    words[key].add((None, role))
    return outputs, stores, words


def _sources(stores, known, outputs):
    """Propagate known destinations through exact copies to a fixed point."""
    parents, sinks = defaultdict(set), defaultdict(set)
    for source, edges in stores.items():
        for dest, role in edges:
            if role in _WORD:
                sinks[source].add((None, role))
            elif dest in known:
                sinks[source].add((known[dest], role))
            elif role == "source" and dest in outputs:
                sinks[source].update(outputs[dest])
            elif role == "source" and dest in stores:
                parents[dest].add(source)
            else:
                sinks[source].add((None, role))
    pending = set(sinks)
    while pending:
        dest = pending.pop()
        for source in parents[dest]:
            if not sinks[dest] <= sinks[source]:
                sinks[source].update(sinks[dest])
                pending.add(source)
    return sinks


def recover(mod, program, views, candidates, targets):
    """Prefer a unique output, then a destination, word lane or decoded binding."""
    if not candidates:
        return {}
    cells = set().union(*candidates.values())
    code = {a for a in cells if mod.instruction_cells[a]}
    bindings = mod.access.bindings(program.starts, code) if code else {}
    values = _values(mod, cells)
    outputs, stores, words = _dependencies(mod, program.names, targets, candidates)
    sources = _sources(stores, views, outputs)
    result = {}
    for key, points in candidates.items():
        sinks = {
            _output(dest, role, points, values) if isinstance(dest, tuple) else (dest, role)
            for dest, role in outputs.get(key, sources[key])
        }
        label = _label(sinks, points, values) or _label(words[key], points, values)
        if label:
            result[key] = label
        elif roles := set().union(*(bindings.get(a, ()) for a in points)):
            result[key] = _binding(roles)
    return result

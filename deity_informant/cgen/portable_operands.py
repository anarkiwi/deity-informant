"""Resolve modified instruction bytes from data flow and their decoded bindings."""

from collections import defaultdict
from functools import reduce
from operator import or_

from . import arithmetic

_INPUT = {
    "arith.addi": "addend",
    "arith.ori": "bits",
    "arith.andi": "mask_input",
    "arith.xori": "xor_input",
}


def _contributors(fn, value):
    """Trace a payload back to loads, preserving the operation nearest each input."""
    todo, seen = [(value, "source")], set()
    while todo:
        v, role = todo.pop()
        if (v, role) in seen:
            continue
        seen.add((v, role))
        if v in fn.arg_src:
            todo.extend((op.args[i], role) for op, i, _ in fn.arg_src[v])
        elif op := fn.defs.get(v):
            if op.name == "memref.load":
                yield op, role
            elif op.name == "arith.select":
                todo.extend((x, role) for x in op.args[1:])
            elif op.name in arithmetic.CASTS:
                todo.append((op.args[0], role))
            elif pair := arithmetic.joined_bytes(fn, v):
                todo.extend(zip(pair, ("word_hi", "word_lo")))
            elif op.name == "arith.subi":
                todo.extend(zip(op.args, ("minuend", "subtrahend")))
            elif op.name in _INPUT:
                todo.extend((x, _INPUT[op.name]) for x in op.args)


def _device(names, addresses):
    """Physical byte and logical register shared by every certified destination."""
    regs = [names(a) for a in addresses] if names else []
    if not regs or any(not r or r.addr != a for r, a in zip(regs, addresses)):
        return None, None
    physical = {r.name.lower() for r in regs}
    words = {r.part.name.lower() if r.part else None for r in regs}
    return (
        physical.pop() if len(physical) == 1 else None,
        words.pop() if len(words) == 1 else None,
    )


def _sinks(fn, names, targets, views):
    """Use exact device identities and known destination roles of memory copies."""
    for op in fn.walk():
        if op.prop("callee") == "@io_write" and not op.prop("di.bus"):
            byte, word = _device(names, targets(fn, op))
            yield op.args[1], byte, word, True
        elif op.name == "memref.store" and (obj := fn.mod.storage.get(op)):
            base = 0
            if obj.size != 1 and not obj.lane:
                if not (pair := fn.byte_index(op)):
                    continue
                base = pair[0] - obj.low
            yield op.args[0], views.get((obj.name, base)), None, False


def _binding(roles):
    """Retain every variant when the same storage has several instruction uses."""
    uses = defaultdict(set)
    for instruction, role in roles:
        uses[role].add(instruction)
    return "_or_".join("_".join((*sorted(names), role)) for role, names in sorted(uses.items()))


def _label(sinks, points, fetches):
    if len(sinks) != 1:
        return None
    name, role = next(iter(sinks))
    if role in ("word_hi", "word_lo"):
        return f"{name}_{role}" if name else role
    if not name:
        return None
    if role == "bits" and all(fetches.get(a) for a in points):
        mask = reduce(or_, (int(v) for a in points for v in fetches[a]))
        if mask and not mask & 0xF0:
            role = "low_bits"
        elif mask and not mask & 0x0F:
            role = "high_bits"
    return f"{name}_{role}"


def recover(mod, program, views, candidates, targets):
    """Prefer a unique output, then a destination, then the actual instruction operand."""
    if not candidates:
        return {}
    cells = set().union(*candidates.values())
    bindings = mod.access.bindings(program.starts, cells)
    fetches = {a: v for a, v in (mod.proof.fetches or {}).items() if a in cells}
    for (_, write), addresses in mod.proof.accesses.items():
        if not write:
            for a in addresses:
                fetches.pop(a, None)
    outputs, stores = defaultdict(set), defaultdict(set)
    for fn in mod.funcs:
        for value, name, word, device in _sinks(fn, program.names, targets, views):
            for load, role in _contributors(fn, value):
                obj = mod.storage.get(load)
                if obj and (key := (obj.name, 0)) in candidates:
                    target = word if role in ("word_hi", "word_lo") else name
                    (outputs if device else stores)[key].add((target, role))
    result = {}
    for key, points in candidates.items():
        roles = set().union(*(bindings[a] for a in points))
        label = _label(outputs[key] or stores[key], points, fetches)
        if label or roles:
            result[key] = label or _binding(roles)
    return result

"""Identify sentinel probes and position advances on surviving SSA sequence reads."""

from collections import defaultdict
from functools import lru_cache
import re

from . import mlir


def _constant(fn, v):
    n = fn.const_of(v)
    return n if n is None else n & ((1 << fn.width(v)) - 1)


def _byte(fn, v):
    """An unsigned widening preserves an address component, truncation does not."""
    while cast := fn.defining(v, "arith.extui", "arith.index_castui"):
        if fn.width(cast.args[0]) > fn.width(v):
            break
        v = cast.args[0]
    return v


def _resets(blocks, branch, start, merge):
    """All returning paths of the reset arm converge with the same SSA values."""
    todo, seen, values = [start], {branch}, set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        end = blocks[name].ops[-1]
        if end.name == "func.call" and end.prop("callee") == "@trap":
            continue
        if not end.succs or branch in end.succs:
            return None
        for target, indices, _ in end.edges():
            if target == merge:
                values.add(tuple(end.args[i] for i in indices))
            else:
                todo.append(target)
    return values.pop() if len(values) == 1 else None


def _store(fn, ops):
    """First effect, if it writes one known cell."""
    for op in ops:
        if op.name == "func.call":
            break
        if op.name == "memref.store":
            return _cell(fn, op), op.args[0]
    return None, None


def _written_choice(fn, read, parts, reset, cont):
    """Either each arm writes the cursor or the sentinel overwrites a shared advance."""
    cell, v = _store(fn, reset.ops)
    if not cell:
        return None
    other, x = _store(fn, cont.ops)
    if not other:
        if any(op.name in ("func.call", "memref.store") for op in cont.ops):
            return None
        block, i = fn.where[id(read)]
        if any(op.name in ("func.call", "memref.store") for op in block.ops[i + 1 :]):
            return None
        other, x = _store(fn, reversed(block.ops[:i]))
    if other != cell or x == v or x not in parts:
        return None
    step = fn.defining(x, "arith.addi", "arith.subi")
    if step and any(_source(fn, a) == cell for a in step.args):
        return v, x
    return None


def _branch(fn, blocks, op, probe, read):
    yes, no = op.edges()
    reset, cont = (yes, no) if probe[1] == 0 else (no, yes)
    parts = {_byte(fn, v) for v in read[1]}
    stores = _written_choice(fn, read[0], parts, blocks[reset[0]], blocks[cont[0]])
    if stores:
        yield stores
    elif any(_byte(fn, op.args[i]) in parts for i in cont[1]):
        values = _resets(blocks, fn.where[id(op)][0].name, reset[0], cont[0])
        if values:
            for v, i in zip(values, cont[1], strict=True):
                x = op.args[i]
                if v != x and _byte(fn, x) in parts:
                    yield v, x


def _choices(fn, reads):
    """Selects and direct argument transfers with a converging reset arm."""
    blocks = {b.name: b for b in fn.blocks}
    for op in fn.walk():
        if op.name not in ("arith.select", "cf.cond_br"):
            continue
        probe = _probe(fn, op.args[0], reads)
        if not probe:
            continue
        if op.name == "arith.select":
            yield (*probe, *op.args[1:])
            continue
        yes, no = op.edges()
        if yes[0] == no[0]:
            for i, j in zip(yes[1], no[1], strict=True):
                if op.args[i] != op.args[j]:
                    yield (*probe, op.args[i], op.args[j])
        elif probe[1] in (0, 1):
            for v, x in _branch(fn, blocks, op, probe, reads[probe[0]]):
                yield (*probe, v, x) if probe[1] == 0 else (*probe, x, v)


def _sentinels(modules):
    """Read single-byte literals across all state modules only for unresolved compares."""

    @lru_cache(maxsize=1)
    def values():
        by_name = defaultdict(list)
        for unit in modules:
            for op in mlir.parse(unit["module"]).regions[0][0].ops:
                if op.name != "memref.global" or op.prop("constant") is None:
                    continue
                if literal := re.fullmatch(
                    r"dense<(-?\d+)> : tensor<1xi8>", op.prop("initial_value") or ""
                ):
                    by_name["@" + op.prop("sym_name")].append(int(literal[1]) & 255)
        return {k: v[0] for k, v in by_name.items() if len(v) == len(modules) and len(set(v)) == 1}

    return values


def _probe(fn, condition, reads):
    test = fn.defining(condition, "arith.cmpi")
    if not test:
        return None
    for x, y in (test.args, reversed(test.args)):
        v = _byte(fn, x)
        if v in reads:
            pred = test.int_prop("predicate")
            value = _constant(fn, y)
            return v, pred, value if value is not None else _source(fn, y)
        if mask := fn.defining(v, "arith.andi"):
            for a in mask.args:
                if _byte(fn, a) in reads:
                    return _byte(fn, a), None, None
    return None


def _cursor(fn, row, address, predicate, sentinel, yes, no, literals):
    reset, candidate = (yes, no) if predicate == 0 else (no, yes)
    pos = _byte(fn, candidate)
    parts = [_byte(fn, v) for v in address]
    value = _constant(fn, reset)
    result = {
        **row,
        "sentinel": sentinel,
        "candidate": candidate,
        "reset": reset if value is None else value,
    }
    if isinstance(sentinel, tuple):
        obj, idx = sentinel
        result["sentinel_storage"] = {"object": obj[1:], "index": idx}
        result["sentinel"] = sentinel = literals().get(obj) if idx == 0 else None
    if predicate not in (0, 1):
        result["reason"] = "predicate"
    elif sentinel is None or sentinel > 255:
        result["reason"] = "sentinel"
    elif all(fn.const_of(p) is not None for p in parts):
        result["reason"] = "address"
    elif pos not in parts:
        result["reason"] = "different_position"
    elif fn.const_of(pos) is not None:
        result["reason"] = "unstable_position"
    else:
        base = parts[1 - parts.index(pos)]
        result.update(recovered=True, base=base, cursor=pos)
    return result


def _cell(fn, op):
    """Object and element identity of an ordinary, unaliased byte access."""
    ref, index = op.args[-2:]
    if obj := fn.defining(ref, "memref.get_global"):
        n = _constant(fn, index)
        return obj.prop("name"), index if n is None else n
    return None


def _source(fn, x):
    op = fn.defining(x, "memref.load")
    return op and _cell(fn, op)


def _increment(fn, x, op):
    if op.name != "arith.addi" or x not in op.args:
        return False
    return _constant(fn, op.args[1 - op.args.index(x)]) == 1


def _stored(fn, v, cell):
    """Require an unconditional write of the low byte in the same block."""
    if not cell:
        return False
    block, start = fn.where[id(fn.defs[v])]
    for user in block.ops[start + 1 :]:
        if user.name == "arith.trunci" and user.args[0] == v:
            v = user.res[0]
        elif user.name == "memref.store" and _cell(fn, user) == cell:
            return user.args[0] == v
        elif user.name == "func.call":
            break
    return False


def _next_read(fn, v, base, op):
    """A later use as the position of the same sequence is independent step evidence."""
    for user in fn.users.get(v, ()):
        if user.name == "arith.extui":
            if _next_read(fn, user.res[0], base, op):
                return True
        elif (
            user.name == "func.call"
            and user.prop("callee") == op.prop("callee")
            and base in user.args
        ):
            return True
    return False


def _separate(low, high):
    """Unequal dynamic indices alone do not prove distinct cells."""
    return bool(
        low
        and high
        and (
            low[0] != high[0]
            or (isinstance(low[1], int) and isinstance(high[1], int) and low[1] != high[1])
        )
    )


def _carry(fn, word, nxt):
    join = fn.defining(word, "func.call")
    if not join or not join.where.startswith('"words:'):
        return False
    low, high = (_source(fn, x) for x in join.args)
    return (
        _separate(low, high)
        and _stored(fn, nxt, low)
        and any(
            user.name == "arith.shrui"
            and user.args[0] == nxt
            and fn.where[id(user)][0] is fn.where[id(fn.defs[nxt])][0]
            and _constant(fn, user.args[1]) == 8
            and _stored(fn, user.res[0], high)
            for user in fn.users.get(nxt, ())
        )
    )


def _guarded(fn, word, update, block):
    """A low-byte write plus a carry trap cannot silently wrap the address."""
    join = fn.defining(word, "func.call")
    if not join or not join.where.startswith('"words:'):
        return None
    low, high = join.args
    if not _increment(fn, low, update) or not _separate(_source(fn, low), _source(fn, high)):
        return None
    branch = block.ops[-1]
    if (
        branch.name != "cf.cond_br"
        or branch.succs[0] == branch.succs[1]
        or not _stored(fn, update.res[0], _source(fn, low))
    ):
        return None
    cmp = fn.defining(branch.args[0], "arith.cmpi")
    if not cmp or low not in cmp.args or cmp.int_prop("predicate") != 0:
        return None
    if _constant(fn, cmp.args[1 - cmp.args.index(low)]) != 255:
        return None
    body = next(b.ops for b in fn.blocks if b.name == branch.succs[0])
    if len(body) == 1 and body[0].name == "func.call" and body[0].prop("callee") == "@trap":
        return "carry_trap", low, update.res[0]
    return None


def _step(fn, op, address):
    block, i = fn.where[id(op)]
    for update in block.ops[i + 1 :]:
        if not update.name.startswith("arith."):
            break
        if update.name != "arith.addi":
            continue
        for arg, base in (address, reversed(address)):
            pos = _byte(fn, arg)
            if _constant(fn, base) == 0 and (guard := _guarded(fn, pos, update, block)):
                return guard
            if (
                fn.const_of(pos) is not None
                or pos == _byte(fn, base)
                or not _increment(fn, pos, update)
            ):
                continue
            nxt = update.res[0]
            if _stored(fn, nxt, _source(fn, pos)) or _next_read(fn, nxt, base, op):
                return "advance", pos, nxt
            if _carry(fn, pos, nxt):
                return "carry", pos, nxt
    return None


def _address(fn, op):
    """The byte position and base word before any packed-table rank arithmetic."""
    if op.name == "func.call":
        return op.args
    index = op.args[-1]
    while expr := fn.defs.get(index):
        if expr.name in ("arith.index_castui", "arith.trunci"):
            index = expr.args[0]
            continue
        if expr.name not in ("arith.addi", "arith.shrui", "arith.subi", "arith.divui"):
            break
        if expr.name == "arith.addi":
            for base, pos in (expr.args, reversed(expr.args)):
                join = fn.defining(base, "func.call")
                if join and join.where.startswith('"words:') and fn.types[_byte(fn, pos)] == "i8":
                    return expr.args
        if fn.const_of(expr.args[1]) is not None:
            index = expr.args[0]
        elif expr.name == "arith.addi" and fn.const_of(expr.args[0]) is not None:
            index = expr.args[1]
        else:
            break
    return None


def report(mod, origins, locations, *, modules=()):
    """Count emitted sequence reads with independent selection and step decisions."""
    literals = _sentinels(modules)
    functions = defaultdict(dict)
    for kind, identity, name, op in origins.views:
        if (
            kind != "tables"
            or op.name not in ("func.call", "memref.load")
            or not op.res
            or len(op.args) != 2
        ):
            continue
        if f'"tables:{identity}"' not in locations:
            continue
        helper, load = origins.funcs[name], op
        address = _address(helper, op)
        if not address:
            continue
        if op.name == "func.call":
            helper = origins.funcs[op.prop("callee")[1:]]
            (load,) = (o for o in helper.walk() if o.name == "memref.load")
        table = helper.defs[load.args[0]].prop("name")[1:]
        _, pcs = mod.table_accesses.get(identity, (False, ()))
        row = {
            "function": name,
            "table": table,
            "view_id": identity,
            "pcs": list(pcs),
            "callers": [
                {"function": caller, "location": call.where}
                for caller, call in origins.calls.get(name, ())
            ],
            "recovered": False,
        }
        functions[name][op.res[0]] = op, address, row
    cursors, positions = [], []
    for name, reads in functions.items():
        fn = origins.funcs[name]
        for v, pred, sentinel, yes, no in _choices(fn, reads):
            _, address, row = reads[v]
            cursors.append(_cursor(fn, row, address, pred, sentinel, yes, no, literals))
        for op, address, row in reads.values():
            if step := _step(fn, op, address):
                kind, pos, nxt = step
                row.update(recovered=True, kind=kind, cursor=pos, advanced=nxt)
            else:
                row["reason"] = "no_proven_step"
            positions.append(row)
    return {"cursors": cursors, "position_reads": positions}

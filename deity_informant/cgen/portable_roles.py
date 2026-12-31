"""Roles of addressable storage from source and sink reachability in lifted SSA."""

from collections import defaultdict

from .func import is_write


def _transfer(op, sinks, parents):
    """Classify terminal uses. Arithmetic carries all input dependencies except predicates."""
    args = op.args
    if op.name.startswith("arith."):
        if op.name == "arith.select":
            sinks[args[0]].add("predicate")
            args = args[1:]
        for result in op.res:
            parents[result].update(args)
    elif op.name in ("cf.switch", "cf.cond_br"):
        sinks[args[0]].add("predicate")
    elif op.name in ("memref.load", "memref.store"):
        sinks[args[-1]].add("selector")
        if is_write(op):
            sinks[args[0]].add("store_data")
    elif op.name == "func.return":
        for arg in args:
            sinks[arg].add("result")
    elif op.name == "func.call":
        if op.prop("callee") in ("@io_write", "@io_read"):
            sinks[args[0]].add("io_selector")
            if is_write(op):
                sinks[args[1]].add("io_data")
        else:
            for arg in args:
                sinks[arg].add("argument")


def _feeds(f):
    """Solve reverse dataflow over block arguments, including cycles."""
    sinks, parents = defaultdict(set), defaultdict(set)
    for arg, incoming in f.arg_src.items():
        parents[arg].update(op.args[i] for op, i, _ in incoming)
    for op in f.walk():
        _transfer(op, sinks, parents)
    pending = set(sinks)
    while pending:
        v = pending.pop()
        for x in parents.get(v, ()):
            if not sinks[v] <= sinks[x]:
                sinks[x].update(sinks[v])
                pending.add(x)
    return sinks


def _inputs(f, value):
    """All immediate producers flowing into a store, through incoming CFG edges."""
    for v in alternatives(f, value, selects=False):
        if (op := f.defs.get(v)) is None:
            yield "parameter"
        elif op.name == "arith.constant":
            yield "literal"
        elif op.name == "memref.load":
            if op.args[0] == f.symbols:
                yield "symbol"
            else:
                yield "indexed" if f.const_of(f.address(op)) is None else "copy"
        elif op.name == "func.call":
            yield "io" if op.prop("callee") == "@io_read" else "result"
        elif op.name.startswith("arith."):
            yield "computed"


def _role(values, write):
    return "_".join(sorted(values)) + ("_store" if values and write else "")


def classify(mod, accesses, *, label=_role):
    """Return roles per storage byte and the independent evidence per operation."""
    inputs, feeds, local = defaultdict(set), defaultdict(set), {}
    for fn, rows in accesses.items():
        sinks = _feeds(fn)
        for op, targets in rows:
            write = is_write(op)
            if write:
                values = set(_inputs(fn, op.args[int(op.name == "func.call")]))
            else:
                values = sinks[op.res[0]]
            local[op] = _role(values, write)
            for a in targets:
                (inputs if write else feeds)[a].update(values)
    if mod.proof:
        for (pc, write, slot), at in (mod.proof.slots or {}).items():
            if not write and mod.access.slot(pc, slot) in ("pointer-low", "pointer-high"):
                for a in at:
                    feeds[int(a)].add("pointer")
    roles = {a: label(v, True) for a, v in inputs.items() if v}
    roles.update((a, label(v, False)) for a, v in feeds.items() if v)
    promoted = set(mod.scalars.values()).union(*mod.fields.values())
    operands = {int(a): sorted(feeds.get(a, ())) for a in sorted(promoted) if mod.operand_cells[a]}
    return roles, local, {a for a, v in feeds.items() if "selector" in v}, operands


def store_only(mod, operands, accesses):
    """Emitted stores without a surviving load, treating unknown reads as may-alias."""
    written, read = set(), set()
    for rows in accesses.values():
        for op, targets in rows:
            if is_write(op):
                written.update(targets)
            elif targets:
                read.update(targets)
            else:
                for obj in (mod.storage[op], *mod.scalar_accesses.get(op, ())):
                    if obj.name in mod.scalars:
                        read.add(mod.scalars[obj.name])
                    read.update(mod.fields.get(obj.name, ()))
    return sorted(a for a in written - read if a in operands and not operands[a])


def alternatives(fn, value, *, selects=True):
    """Value alternatives at a store, through block arguments and optionally selects."""
    todo, seen = [value], set()
    while todo:
        v = todo.pop()
        if v in seen:
            continue
        seen.add(v)
        if v in fn.arg_src:
            todo.extend(op.args[i] for op, i, _ in fn.arg_src[v])
        elif selects and (op := fn.defining(v, "arith.select")):
            todo.extend(op.args[1:])
        else:
            yield v


def _independent(fn, value, cells, targets):
    """An expression over literals and loads proven disjoint from the written cells."""
    todo, seen = [value], set()
    while todo:
        v = todo.pop()
        if v in seen:
            continue
        seen.add(v)
        op = fn.defs.get(v)
        if op is None:
            return False
        if op.name == "memref.load":
            if not targets.get(op) or not cells.isdisjoint(targets[op]):
                return False
        elif op.name.startswith("arith."):
            todo.extend(op.args)
        else:
            return False
    return True


def _update(fn, store, v, cells, targets):
    """Match an exact load and update at the same SSA address, or a replacement."""
    if mask := fn.defining(v, "arith.andi"):
        bound = fn.const_of(mask.args[1])
        if (
            bound is not None
            and bound > 0
            and not bound & (bound + 1)
            and fn.defining(mask.args[0], "arith.addi", "arith.subi")
        ):
            v = mask.args[0]
    update = fn.defining(v, "arith.addi", "arith.subi", "arith.xori")
    if update:
        for i, x in enumerate(update.args):
            load = fn.defining(x, "memref.load")
            if not load or load.args[0] != store.args[1]:
                continue
            if fn.address(load) != fn.address(store) and not (
                (pair := fn.byte_index(store)) and pair == fn.byte_index(load)
            ):
                continue
            rhs = update.args[1 - i]
            n = fn.const_of(rhs)
            if update.name == "arith.xori":
                return ("flip", n & 255) if n else None
            if i and update.name == "arith.subi":
                return None
            sign = -1 if update.name == "arith.subi" else 1
            if n:
                return "step", sign * n
            if n is None and _independent(fn, rhs, cells, targets):
                return "rate", sign
    if fn.byte_index(store) and _independent(fn, v, cells, targets):
        return "replace", v
    return None


def movements(accesses, selectors):
    """Classify the changes each store makes, independently of its SSA sinks."""
    for fn, rows in accesses.items():
        targets = dict(rows)
        for op, at in rows:
            if op.name != "memref.store" or not at:
                continue
            cells = set(at)
            changes = {_update(fn, op, v, cells, targets) for v in alternatives(fn, op.args[0])}
            if not changes or None in changes:
                continue
            kinds = {kind for kind, _ in changes}
            role = None
            if kinds == {"flip"}:
                role = "flag"
            elif kinds == {"step"}:
                role = "counter"
                if cells <= selectors:
                    role = "cursor"
            elif kinds == {"replace"}:
                role = "latch"
            elif "rate" in kinds and kinds <= {"step", "rate"}:
                role = "sweep" if len({n > 0 for _, n in changes}) == 2 else "accumulator"
            if role:
                yield {
                    "function": fn.name,
                    "pcs": fn.mod.copies_of(fn.name, op.pc),
                    "targets": list(at),
                    "role": role,
                    "changes": sorted(changes),
                    "address": fn.address(op),
                    "indexed": fn.byte_index(op),
                }

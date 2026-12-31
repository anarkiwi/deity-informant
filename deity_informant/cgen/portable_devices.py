"""Recover indexed device addresses and ordered word writes in executable SSA."""

from collections import Counter
from dataclasses import replace
import re

from deity_informant_emitc.ir import Block

from . import arithmetic, mlir, portable_selectors


def offsets(mod, images, targets):
    """Index exact, immutable table reads by their lowering provenance."""
    written = set().union(*(at for (_, write), at in mod.path_accesses.items() if write))
    images = tuple(images)
    tables = {}
    for fn in mod.funcs:
        for op in fn.walk():
            if op.name != "memref.load" or op.view_id not in mod.slices:
                continue
            base, _ = mod.slices[op.view_id]
            obj = mod.storage[op]
            cells = targets(fn, op)
            if (
                not cells
                or not written.isdisjoint(cells)
                or not all(0 <= a - base < 256 for a in cells)
            ):
                continue
            values = {tuple(int(image[a]) for a in cells) for image in images}
            if len(values) == 1:
                tables[op.view_id] = (
                    obj.name,
                    base - obj.low,
                    tuple(zip((a - base for a in cells), values.pop())),
                )
    return tables


def _index(f, value):
    """Split an array subscript into its constant origin and a byte selector."""
    cast = f.defining(value, "arith.index_castui")
    if not cast:
        return None, None
    value, offset = cast.args[0], 0
    if f.types[value] == "i8":
        return value, offset
    if add := f.defining(value, "arith.addi"):
        value, literal = add.args
        offset = f.const_of(literal)
    ext = f.defining(value, "arith.extui")
    if ext and f.types[ext.args[0]] == "i8":
        return ext.args[0], offset
    return None, None


def _selector(f, value, tables, reg, names):
    load = f.defining(value, "memref.load")
    if not load or not (tag := re.search(r'"tables:(\d+)"', load.where)):
        return None
    row = tables.get(int(tag[1])) if tables else None
    source = f.defining(load.args[0], "memref.get_global")
    if not row or not source or source.prop("name") != "@" + row[0]:
        return None
    index, origin = _index(f, load.args[-1])
    if origin != row[1]:
        return None
    for i, offset in row[2]:
        if offset != i * reg.stride or names(reg.base + offset) != reg._replace(index=i):
            return None
    return index


def _address(f, add, names):
    ext = f.defining(add.args[0], "arith.extui")
    base = f.const_of(add.args[1])
    if not ext or base is None or f.types[ext.args[0]] != "i8":
        return None
    reg = names(base & 65535)
    if (
        not reg
        or reg.base != base & 65535
        or reg.index != 0
        or reg.stride <= 0
        or reg.base + 255 * reg.stride > 65535
    ):
        return None
    return reg, ext.args[0]


def _operands(f, names):
    result = {}
    for op in f.walk():
        if op.prop("callee") in ("@io_read", "@io_write"):
            add = f.defining(op.args[0], "arith.addi")
            if add and (pair := _address(f, add, names)):
                result[add] = pair
    return result


def _fresh(name, reserved):
    candidate = name
    i = 1
    while candidate in reserved:
        candidate = f"{name}_{i}"
        i += 1
    reserved.add(candidate)
    return candidate


def _addresses(f, context, tables, names, operands, direct):
    """Replace a base plus byte offset only when all producers imply the same index."""
    semantics, reserved, declarations = context
    found = {}
    for add, (reg, offset) in operands.items():
        selector = direct.get(offset) or _selector(f, offset, tables, reg, names)
        if not selector:
            continue
        if reg.name in reserved and reg not in declarations:
            continue
        if reg not in declarations:
            symbol = _fresh("address_" + reg.name.lower(), reserved)
            declarations[reg] = symbol
            reserved.add(reg.name)
            semantics.indexed[symbol] = (reg.name, reg.base, reg.stride, reg.selector)
            semantics.sinks["io_write", 1, symbol] = reg.name.lower()
        add.name = "func.call"
        add.props = f"callee = @{declarations[reg]}"
        add.args = [selector]
        add.types = (["i8"], ["i16"])
        found[add.res[0]] = reg, selector
    return found


def _lane(f, op, found):
    if op.prop("callee") != "@io_write" or op.args[0] not in found:
        return None
    reg, selector = found[op.args[0]]
    stem, _, lane = reg.name.lower().rpartition("_")
    part = arithmetic.word_part(f, op.args[1])
    if not part or not stem or lane != ("hi" if part[1] == arithmetic.HIGH_CALL else "lo"):
        return None
    return (stem, reg.base - (lane == "hi"), reg.stride, selector, part[0]), lane, reg.selector


def _shadow(f, store, records):
    ref = f.defining(store.args[1], "memref.get_global")
    if not ref:
        return None
    index, offset = _index(f, store.args[2])
    if not index or offset is None:
        return None
    if ref.prop("name")[1:] not in records:
        return index
    shift = f.defining(index, "arith.shli")
    return shift.args[0] if shift and f.const_of(shift.args[1]) is not None else None


def _writes(f, effects, found, records):
    """Recognize adjacent effects, including optional state stores and bus cycles."""
    groups = []
    pending = []
    for op in effects:
        if op.name == "memref.store" or op.prop("callee") == "@io_bus_read":
            pending.append(op)
            continue
        lane = _lane(f, op, found)
        row = None
        if lane:
            group = [op]
            if pending and pending[-1].prop("callee") == "@io_bus_read":
                bus = pending.pop()
                if bus.args != op.args[:1] or f.uses.get(bus.res[0]):
                    groups.clear()
                    pending.clear()
                    continue
                group.insert(0, bus)
            if pending and pending[-1].name == "memref.store" and pending[-1].args[0] == op.args[1]:
                row = _shadow(f, pending[-1], records)
                if row:
                    group.insert(0, pending.pop())
            if pending:
                groups.clear()
            if groups:
                prev, first, before = groups.pop()
                if prev[0] == lane[0] and prev[1] != lane[1] and first == row:
                    yield lane, row, before + group
                    pending.clear()
                    continue
            groups.append((lane, row, group))
        else:
            groups.clear()
        pending.clear()


def _body(f, effects, arguments, found):
    """Clone only pure dependencies rooted in parameters or constants."""
    available = set(arguments)
    body = Block("entry", [(v, f.types[v]) for v in arguments])

    def include(v):
        if v in available:
            return True
        op = f.defs.get(v)
        if not op or not (
            v in found
            or op.name
            in (
                "arith.constant",
                "arith.trunci",
                "arith.shrui",
                "arith.addi",
                "arith.index_castui",
                "arith.extui",
                "arith.shli",
                "memref.get_global",
            )
        ):
            return False
        if not all(map(include, op.args)):
            return False
        available.add(v)
        body.ops.append(replace(op, parent=body))
        return True

    for op in effects:
        if not all(map(include, op.args)):
            return None
        body.ops.append(replace(op, parent=body))
    body.ops.append(mlir.Op("func.return", [], [], "", []))
    return body


def _key(body):
    """Compare straight-line slices by typed def-use order, including storage symbols."""
    ids = {v: i for i, (v, _) in enumerate(body.args)}
    yield tuple(t for _, t in body.args)
    for op in body.ops:
        yield op.name, op.props, op.attrs, tuple(map(tuple, op.types)), tuple(
            ids[v] for v in op.args
        )
        for v in op.res:
            ids[v] = len(ids)


def _extract(f, found, context, helpers):
    semantics, reserved, _ = context
    for block in f.blocks:
        effects = [
            op
            for op in block.ops
            if not (
                op.name.startswith("arith.")
                or op.name == "memref.get_global"
                or op.res
                and op.res[0] in found
            )
        ]
        changed = {}
        for lane, row, group in _writes(f, effects, found, semantics.records):
            (stem, _, _, selector, word), last, hint = lane
            args = [selector, *([row] if row and row != selector else []), word]
            body = _body(f, group, args, found)
            if not body:
                continue
            order = "hi_lo" if last == "lo" else "lo_hi"
            key = tuple(_key(body))
            types = [f.types[v] for v in args]
            if key in helpers:
                name, copies = helpers[key]
                copies.append(body)
            else:
                target = stem if row else stem + "_io_only"
                name = _fresh(f"write_{target}_{order}", reserved)
                params = (hint, "record_index", stem) if len(args) == 3 else (hint, stem)
                semantics.parameters[name] = params
                helpers[key] = name, [body]
            changed.update(dict.fromkeys(group))
            changed[group[-1]] = mlir.Op(
                "func.call", [], args, f"callee = @{name}", [], (types, []), parent=block
            )
        if changed:
            block.ops = [call for op in block.ops if (call := changed.get(op, op))]


def _prune(f, found):
    """Discard unused pure address and lane expressions without discarding any load."""
    users = Counter(arg for op in f.walk() for arg in op.args)
    dead = set()
    pending = list(f.defs.keys() - users.keys())
    while pending:
        v = pending.pop()
        op = f.defs.get(v)
        if (
            op
            and len(op.res) == 1
            and (v in found or op.name.startswith("arith.") or op.name == "memref.get_global")
        ):
            dead.add(op)
            for arg in op.args:
                users[arg] -= 1
                if not users[arg]:
                    pending.append(arg)
    for block in f.blocks:
        block.ops = [op for op in block.ops if op not in dead]


def recover(ops, semantics, tables, names):
    """Keep the metadata and private declarations local to one translation unit."""
    if not names:
        return {}
    reserved = {op.prop("sym_name") for op in ops} | set(semantics.views.values())
    declarations, helpers = {}, {}
    context = semantics, reserved, declarations
    functions, private = {}, set()
    for fn in ops:
        if fn.name == "func.func" and fn.regions[0] and fn.regions[0][0].ops:
            name = fn.prop("sym_name")
            functions[name] = mlir.Values(fn.regions[0])
            if fn.prop("sym_visibility") == "private":
                private.add(name)
    operands = {name: _operands(f, names) for name, f in functions.items()}
    direct = portable_selectors.recover(functions, private, operands, semantics, names)
    for name, f in functions.items():
        found = _addresses(f, context, tables, names, operands[name], direct.get(name, {}))
        if found:
            _extract(f, found, context, helpers)
        if found or name in direct:
            _prune(f, found)
    for symbol in declarations.values():
        props = f'function_type = (i8) -> i16, sym_name = "{symbol}", sym_visibility = "private"'
        ops.append(mlir.Op("func.func", [], [], props, [[]]))
    origins = {}
    for name, copies in helpers.values():
        body = copies[0]
        if len(copies) > 1:
            for column in zip(*(b.ops for b in copies), strict=True):
                labels = tuple(dict.fromkeys(op.where for op in column))
                if len(labels) > 1:
                    tag = f'"transfer:{len(origins)}"'
                    origins[tag] = labels
                    column[0].where = tag
        signature = ", ".join(t for _, t in body.args)
        props = (
            f"function_type = ({signature}) -> (), "
            f'sym_name = "{name}", sym_visibility = "private"'
        )
        ops.append(mlir.Op("func.func", [], [], props, [[body]]))
    return origins

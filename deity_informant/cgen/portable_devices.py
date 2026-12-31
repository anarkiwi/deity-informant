"""Recover indexed device addresses and ordered word writes in executable SSA."""

from collections import Counter
from dataclasses import replace
import re

from deity_informant_emitc.ir import Block

from . import mlir, portable_fields, portable_selectors, portable_shifts, portable_words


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


def _symbol(context, reg):
    semantics, reserved, declarations = context
    if reg.name in reserved and reg not in declarations:
        return None
    if reg not in declarations:
        symbol = _fresh("address_" + reg.name.lower(), reserved)
        declarations[reg] = symbol
        reserved.add(reg.name)
        semantics.indexed[symbol] = (reg.name, reg.base, reg.stride, reg.selector)
        semantics.sinks["io_write", 1, symbol] = reg.name.lower()
    return declarations[reg]


def _addresses(f, context, tables, names, operands, direct):
    """Replace a base plus byte offset only when all producers imply the same index."""
    found = {}
    for add, (reg, offset) in operands.items():
        selector = direct.get(offset) or _selector(f, offset, tables, reg, names)
        if not selector or not (symbol := _symbol(context, reg)):
            continue
        add.name = "func.call"
        add.props = f"callee = @{symbol}"
        add.args = [selector]
        add.types = (["i8"], ["i16"])
        found[add.res[0]] = reg, selector
    return found


def _field(left, right):
    """Validate two complementary parts of the same logical register instance."""
    a, selector = left
    b, other = right
    if (
        not a.part
        or not b.part
        or (a.part.name, a.part.width) != (b.part.name, b.part.width)
        or selector != other
        or (a.index, a.stride, a.selector) != (b.index, b.stride, b.selector)
    ):
        return None
    lo, hi = sorted((a.part, b.part), key=lambda p: p.shift)
    if (
        lo.shift != 0
        or not 1 <= hi.shift <= 8
        or not 1 <= hi.width - hi.shift <= 8
        or lo.mask != (1 << hi.shift) - 1
        or hi.mask != (1 << (hi.width - hi.shift)) - 1
    ):
        return None
    return hi


def _row(f, op, records):
    ref = f.defining(op.args[-2], "memref.get_global")
    if not ref:
        return None
    index, offset = _index(f, op.args[-1])
    if not index or offset is None:
        return None
    if ref.prop("name")[1:] not in records:
        return index
    shift = f.defining(index, "arith.shli")
    return shift.args[0] if shift and f.const_of(shift.args[1]) is not None else None


def _writes(f, effects, found, records):
    """Match two consecutive writes with optional bus cycles and paired state effects."""
    previous = None
    floor = 0
    for end, op in enumerate(effects):
        if op.prop("callee") != "@io_write" or op.args[0] not in found:
            continue
        start = end
        if start > floor and effects[start - 1].prop("callee") == "@io_bus_read":
            bus = effects[start - 1]
            if bus.args != op.args[:1] or f.uses.get(bus.res[0]):
                previous = None
                continue
            start -= 1
        before = previous
        previous = start, end
        if not before:
            continue
        first, last = before
        left = effects[last]
        reg, selector = found[left.args[0]]
        part = _field((reg, selector), found[op.args[0]])
        if not part:
            continue
        row, loads = None, False
        if start == last + 2:
            middle = effects[last + 1]
            a, b = left.args[1], op.args[1]
            if middle.name == "memref.store" and middle.args[0] == a and end + 1 < len(effects):
                end += 1
                x, y = middle, effects[end]
                if y.name != "memref.store" or y.args[0] != b:
                    continue
            elif first > floor:
                first -= 1
                x, y = effects[first], middle
                if x.name == y.name == "memref.load":
                    if x.res != [a] or y.res != [b] or f.uses[a] != 1 or f.uses[b] != 1:
                        continue
                    loads = True
                elif (
                    x.name != "memref.store" or y.name != x.name or (x.args[0], y.args[0]) != (a, b)
                ):
                    continue
            else:
                continue
            row = _row(f, x, records)
            if not row or row != _row(f, y, records):
                continue
        elif start != last + 1:
            continue
        yield reg, selector, part, (left, op), row, loads, effects[first : end + 1]
        previous = None
        floor = end + 1


def _body(f, effects, arguments, found, word, split, lanes, fixed):
    """Clone pure dependencies and the matched effect sequence, in order."""
    available = set(arguments)
    body = Block("entry", [(v, f.types[v]) for v in arguments])

    def include(v):
        if v in available:
            return True
        op = fixed.get(v) or f.defs.get(v)
        if not op or not (
            v in found or op.name.startswith("arith.") or op.name == "memref.get_global"
        ):
            return False
        if not all(map(include, op.args)):
            return False
        available.add(v)
        body.ops.append(replace(op, parent=body))
        return True

    if word:
        builder = portable_fields.Builder(f, body)
        low, high = builder.lanes(word, split)
        available.update((low, high))
        body.ops.extend(builder.ops)
    for op in effects:
        args = list(op.args)
        if word and (op.name == "memref.store" or op.prop("callee") == "@io_write"):
            pos = int(op.name != "memref.store")
            args[pos] = high if args[pos] == lanes[1] else low
        if not all(map(include, args)):
            return None
        body.ops.append(replace(op, args=args, parent=body))
        available.update(op.res)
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


def _extract(f, found, context, helpers, join):
    semantics, reserved, _ = context
    propagate = False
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
        for reg, selector, part, pair, row, loads, group in _writes(
            f, effects, found, semantics.records
        ):
            builder = portable_fields.Builder(f, block)
            stem = part.name.lower()
            lanes = tuple(op.args[1] for op in pair)
            if reg.part.shift:
                lanes = lanes[::-1]
            word = None if loads else builder.word(*lanes, part, join)
            if not loads and not word:
                continue
            fixed = {}
            if not selector and reg.index is not None:
                if not 0 <= reg.index < 256 or reg.stride <= 0:
                    continue
                selector = builder.literal(reg.index, "i8")
                for write in pair:
                    addr = write.args[0]
                    base = found[addr][0]._replace(index=0)
                    if symbol := _symbol(context, base):
                        fixed[addr] = mlir.Op(
                            "func.call",
                            [addr],
                            [selector],
                            f"callee = @{symbol}",
                            [],
                            (["i8"], ["i16"]),
                        )
                if len(fixed) != 2:
                    continue
            params = {}
            if selector:
                params[selector] = reg.selector
            if row:
                params.setdefault(row, "record_index")
            if word:
                params[word] = stem
            args = list(params)
            body = _body(f, group, args, found, word, part.shift, lanes, fixed)
            if not body:
                continue
            order = "hi_lo" if reg.part.shift else "lo_hi"
            key = tuple(_key(body))
            types = [f.types[v] for v in args]
            if key in helpers:
                name, copies = helpers[key]
                copies.append(body)
            else:
                suffix = "_from_state" if loads else "" if row else "_io_only"
                name = _fresh(f"write_{stem}{suffix}_{order}", reserved)
                semantics.parameters[name] = tuple(params.values())
                for i, arg in enumerate(args):
                    if arg in (selector, word):
                        semantics.sinks[name, i] = params[arg]
                    elif semantics.flow is not None:
                        semantics.flow.weak.add((name, i))
                helpers[key] = name, [body]
            propagate |= any(
                op.name == "func.call" and all(a in f.arg_src for a in op.args)
                for op in builder.ops
            )
            changed.update(dict.fromkeys(group, ()))
            changed[group[-1]] = [
                *builder.ops,
                mlir.Op(
                    "func.call",
                    [],
                    args,
                    f"callee = @{name}",
                    [],
                    (types, []),
                    parent=block,
                ),
            ]
        if changed:
            block.ops = [new for op in block.ops for new in changed.get(op, (op,))]

    return propagate


def _fixed(f, names):
    for op in f.walk():
        if op.prop("callee") == "@io_write":
            addr = op.args[0]
            value = f.const_of(addr)
            if value is not None:
                reg = names(value & 65535)
                if reg and reg.part and reg.addr == value & 65535:
                    yield addr, (reg, None)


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
    join = None
    propagate = []
    for fn in ops:
        if fn.name == "func.func" and fn.regions[0] and fn.regions[0][0].ops:
            name = fn.prop("sym_name")
            functions[name] = mlir.Values(fn.regions[0])
            if fn.prop("sym_visibility") == "private":
                private.add(name)
                if portable_words._join(fn):
                    join = name
    operands = {name: _operands(f, names) for name, f in functions.items()}
    direct = portable_selectors.recover(functions, private, operands, semantics, names)
    for name, f in functions.items():
        found = _addresses(f, context, tables, names, operands[name], direct.get(name, {}))
        found.update(_fixed(f, names))
        if found and _extract(f, found, context, helpers, join):
            propagate.append(f)
        if found or name in direct:
            _prune(f, found)
    for f in propagate:
        f.index()
        calls = [op for op in f.walk() if op.prop("callee") == "@" + join]
        portable_words._rewrite(f, calls)
    if propagate:
        semantics.parameters.update(portable_shifts.fold(ops))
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

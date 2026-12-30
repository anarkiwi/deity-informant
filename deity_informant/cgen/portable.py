"""Materialize initialized programs as executable standard MLIR."""

import hashlib
from dataclasses import dataclass, replace
from itertools import count

from deity_informant_analysis import masks

from ..underlay import Unmapped
from . import emit, mlir, portable_tables, portable_views, regions

# Narrow C parameters and results require extension at both ends of the LLVM ABI.
_HOST = {
    "@" + name: tuple(map(mlir.type_list, signature.split(" -> ")))
    for name, signature in emit.EXTERNS.items()
    if name != "codechk"
}


def _abi(types):
    return ", ".join(
        f"{key}_attrs = [{', '.join(['{llvm.zeroext}'] * len(values))}]"
        for key, values in zip(("arg", "res"), types, strict=True)
        if values
    )


def _host(name, args, res=(), where=""):
    types = _HOST[name]
    props = f"callee = {name}, {_abi(types)}"
    return mlir.Op("func.call", res, args, props, [], types, where=where)


def _declarations():
    for name, types in _HOST.items():
        ins, outs = types
        sig = f"({', '.join(ins)}) -> ({', '.join(outs)})"
        props = (
            f"{_abi(types)}, function_type = {sig}, "
            f'sym_name = "{name[1:]}", sym_visibility = "private"'
        )
        yield mlir.generic(mlir.Op("func.func", [], [], props, [[]]))


@dataclass(frozen=True)
class Storage:
    """One connected component of overlapping inclusive access intervals."""

    name: str
    low: int
    high: int
    writable: bool

    @property
    def typ(self):
        return f"memref<{self.high - self.low + 1}xi8>"

    def declaration(self, image):
        data = bytes(image[self.low : self.high + 1])
        const = "" if self.writable else "constant "
        return (
            f'memref.global "private" {const}@{self.name} : {self.typ} '
            f'= dense<"0x{data.hex()}">'
        )


def _storage(intervals, reserved, stable=False, live=None):
    """Share bytes across functions and through chains of partial overlaps."""
    groups = []
    for op, (lo, hi) in sorted(intervals.items(), key=lambda item: item[1]):
        if not groups or lo > groups[-1][1]:
            groups.append([lo, hi, []])
        group = groups[-1]
        group[1] = max(group[1], hi)
        group[2].append(op)
    out = {}
    if stable:
        order = {op: i for i, op in enumerate(intervals)}
        groups.sort(key=lambda group: min(map(order.__getitem__, group[2])))
    for ordinal, (lo, hi, ops) in enumerate(groups):
        name = f"memory_{ordinal}" if stable else f"data_{lo:04x}"
        while name in reserved:
            name += "_"
        writable = any(o.name == "memref.store" or o.prop("callee") == "@io_write" for o in ops)
        writable |= live is not None and live[lo : hi + 1].any()
        obj = Storage(name, lo, hi, writable)
        out.update(dict.fromkeys(ops, obj))
    return out


def _clean(op):
    """Drop lift annotations while retaining operation properties and locations."""
    if not op.attrs:
        return op
    return replace(op, props=op.props.removesuffix(op.attrs).rstrip(", "), attrs="")


def _access(op, obj, fresh):
    ref = fresh()
    yield mlir.Op("memref.get_global", [ref], [], f"name = @{obj.name}", [], ((), (obj.typ,)))
    idx = op.args[-1]
    if obj.low:
        base, idx = fresh(), fresh()
        yield mlir.Op(
            "arith.constant", [base], [], f"value = {obj.low} : index", [], ((), ("index",))
        )
        yield mlir.Op(
            "arith.subi", [idx], [op.args[-1], base], "", [], (("index", "index"), ("index",))
        )
    ins, outs = op.types
    yield replace(
        _clean(op), args=[*op.args[:-2], ref, idx], types=((*ins[:-2], obj.typ, "index"), outs)
    )


def _inside(runs):
    """Test a union of half-open ranges by unsigned modular subtraction."""
    yield "%hit0 = arith.constant false"
    for i, (start, n) in enumerate(runs):
        yield f"%base{i} = arith.constant {start} : i16"
        yield f"%max{i} = arith.constant {n-1} : i16"
        yield f"%off{i} = arith.subi %a, %base{i} : i16"
        yield f"%in{i} = arith.cmpi ule, %off{i}, %max{i} : i16"
        yield f"%hit{i+1} = arith.ori %hit{i}, %in{i} : i1"
    yield f"cf.cond_br %hit{len(runs)}, ^yes, ^no"


def _dispatch(name, callee, obj, mem):
    """Resolve a possible device access or constant-byte check inside the module."""
    check = callee == "@codechk"
    write = callee == "@io_write"
    args = "%a: i16" + (", %v: i8" if check or write else "")
    result = "" if write else " -> i8"
    yield f"func.func private @{name}({args}){result} {{"
    # Device addresses may lie outside the backing object's RAM interval.
    if check:
        runs = masks.runs(mem.constant[obj.low : obj.high + 1])
        yield from _inside([(obj.low + a, n) for a, n in runs])
    else:
        yield from _inside(masks.runs(mem.io))
    yield "^no:" if check else "^yes:"
    if check:
        yield "%zero = arith.constant 0 : i8"
        yield "return %zero : i8"
    elif write:
        yield mlir.generic(_host(callee, ["%a", "%v"]))
        yield "return"
    else:
        yield mlir.generic(_host(callee, ["%a"], ["%byte"]))
        yield "return %byte : i8"
    yield "^yes:" if check else "^no:"
    yield f"%data = memref.get_global @{obj.name} : {obj.typ}"
    yield f"%base = arith.constant {obj.low} : i16"
    yield "%offset = arith.subi %a, %base : i16"
    yield "%i = arith.index_castui %offset : i16 to index"
    if write:
        yield f"memref.store %v, %data[%i] : {obj.typ}"
        yield "return"
    else:
        yield f"%x = memref.load %data[%i] : {obj.typ}"
        if check:
            yield "%different = arith.cmpi ne, %x, %v : i8"
            yield "%changed = arith.extui %different : i1 to i8"
            yield "return %changed : i8"
        else:
            yield "return %x : i8"
    yield "}"


def _prologue(name, rows):
    yield f"func.func @{name}() {{"
    for i, (address, value, write) in enumerate(rows):
        yield f"%a{i} = arith.constant {address} : i16"
        if write:
            yield f"%v{i} = arith.constant {value} : i8"
            yield mlir.generic(_host("@io_write", [f"%a{i}", f"%v{i}"]))
        else:
            yield mlir.generic(_host("@io_read", [f"%a{i}"], [f"%r{i}"]))
    yield "return"
    yield "}"


def _ranges(mod, f, op):
    """Use the lift's address sets or proven hull when SSA ranges alone are broad."""
    lo, hi = f.addr_iv(op)
    if lo != hi:
        if runs := mod.addr_set(f, op):
            return runs
        if bounds := mod.reach_of(f, op, "proven"):
            lo, hi = max(lo, bounds[0]), min(hi, bounds[1])
    return [(lo, hi + 1)]


def _edge_addresses(f, op):
    """Keep constant indices on emitted CFG edges even outside a certified run."""
    if pair := f.byte_index(op):
        base, index = pair
        for branch, pos, _ in f.arg_src.get(index, ()):
            if (value := f.const_of(branch.args[pos])) is not None:
                address = (base + (value & 0xFF)) & 0xFFFF
                yield address, address + 1


def _ram_bounds(mod, f, op, mixed):
    runs = _ranges(mod, f, op)
    if edges := list(_edge_addresses(f, op)):
        runs = regions.union([*runs, *edges])
    lo, hi = runs[0][0], runs[-1][1] - 1
    if mod.below is None:
        if any(mod.mem.io[a:b].any() for a, b in runs):
            certified = mod.certified(f, op)
            if certified and not mod.mem.io[certified].any():
                return lo, hi
            mixed[op] = "@io_read" if op.name == "memref.load" else "@io_write"
    elif mod.below.space(mod.copies_of(f.name, op.pc)) in ("ram", "either"):
        start, stop = f.addr_iv(op)
        if mod.mem.vol[start : stop + 1].any():
            certified = mod.certified(f, op)
            if not certified or mod.mem.vol[certified].any():
                raise Unmapped(f"${op.pc:04X} may use RAM below a device no run fact places")
    return lo, hi


def _intervals(mod, mixed):
    for f in mod.funcs:
        for op in f.walk():
            if op.name in ("memref.load", "memref.store"):
                if op.args[-2] != f.symbols:
                    yield op, _ram_bounds(mod, f, op, mixed)
            elif op.name == "func.call":
                callee = op.prop("callee")
                if callee == "@codechk":
                    yield op, f.addr_iv(op)
                elif callee in ("@io_read", "@io_write"):
                    ram = mod.io_memory(f, op)
                    if ram != []:
                        yield op, (ram[0], ram[-1]) if ram else f.addr_iv(op)


def _function(f, storage, tables, dispatch, views):
    fresh = (f"%local{i}" for i in count() if f"%local{i}" not in f.types).__next__

    def lower(op):
        if op.name == "arith.kfam":
            yield from tables.lower(f, op, fresh)
        elif op.name == "memref.load" and op.args[0] == f.symbols:
            yield mlir.Op(
                "arith.constant",
                op.res,
                [],
                f"value = {f.named(op)} : i8",
                [],
                ((), ("i8",)),
                where=op.where,
            )
        elif op in dispatch:
            target = dispatch[op]
            if op.name == "func.call":
                yield replace(op, props=f"callee = @{target}", attrs="")
            else:
                addr = fresh()
                yield mlir.Op(
                    "arith.index_castui", [addr], [op.args[-1]], "", [], (("index",), ("i16",))
                )
                args = [addr, *op.args[:-2]]
                yield mlir.Op(
                    "func.call",
                    op.res,
                    args,
                    f"callee = @{target}",
                    [],
                    (("i16", *op.types[0][:-2]), op.types[1]),
                    where=op.where,
                )
        elif view := views.lower(f, op, storage.get(op)):
            yield view
        elif op in storage:
            yield from _access(op, storage[op], fresh)
        elif op.name == "func.call" and op.prop("callee") in _HOST:
            yield _host(op.prop("callee"), op.args, op.res, op.where)
        elif op.name != "memref.get_global":
            yield _clean(op)

    blocks = [replace(b, ops=[x for op in b.ops for x in lower(op)]) for b in f.blocks]
    return mlir.generic(replace(_clean(f.op), regions=[blocks]))


def materialize(mod, states, prologue, *, stable=False):
    """Emit and verify a self-contained module per initial state, with ordinary host calls."""
    reserved = {o.prop("sym_name") for o in mod.top.regions[0][0].ops} | {prologue}
    for i, op in enumerate(op for f in mod.funcs for op in f.walk()):
        if op.name in ("arith.ori", "memref.load", "memref.store", "func.call"):
            op.view_id = i
    mixed = {}
    storage = _storage(dict(_intervals(mod, mixed)), reserved, stable, mod.live)
    mod.allocations = {obj.name: (obj.low, obj.high) for obj in storage.values()}
    tables = portable_tables.Tables(reserved=reserved)
    dispatch, helpers = {}, {}
    for op, obj in storage.items():
        if op not in mixed and op.name != "func.call":
            continue
        callee = mixed.get(op) or op.prop("callee")
        if (callee, obj) not in helpers:
            name = f"{obj.name}_{callee[1:]}"
            while name in reserved:
                name += "_"
            helpers[callee, obj] = name
            reserved.add(name)
        dispatch[op] = helpers[callee, obj]
    views = portable_views.Views(reserved)
    functions = [_function(f, storage, tables, dispatch, views) for f in mod.funcs]
    body = [mlir.generic(o) for o in tables.globals]
    body.extend(views.definitions())
    for (callee, obj), name in helpers.items():
        body.extend(_dispatch(name, callee, obj, mod.mem))
    modules = []
    for label, image, rows in states:
        lines = ["module {"]
        lines.extend(_declarations())
        lines.extend(obj.declaration(image) for obj in dict.fromkeys(storage.values()))
        lines.extend(body)
        lines.extend(functions)
        if prologue is not None:
            lines.extend(_prologue(prologue, rows))
        lines.append("}")
        text = mlir.invoke(
            mod.prefix,
            ["mlir-opt", "--canonicalize", "--cse", "--symbol-dce", *mlir.PRINT],
            "\n".join(lines),
        )
        modules.append(
            {"state": label, "module": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}
        )
    return modules

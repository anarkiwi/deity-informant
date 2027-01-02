"""Materialize initialized programs as executable standard MLIR."""

import hashlib
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import count, groupby

from deity_informant_analysis import masks
from llvm_irbridge import MLIR, PRINT
from llvm_irbridge.ir import type_list

from ..underlay import Unmapped
from .func import held_runs, is_write
from . import emit, mlir, portable_storage, portable_tables, portable_views, regions

# Narrow C parameters and results require extension at both ends of the LLVM ABI.
_HOST = {
    "@" + name: tuple(map(type_list, signature.split(" -> ")))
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
    lane: portable_storage.Lane | None = None
    origins: tuple = ()
    origin: str = ""

    @property
    def size(self):
        if self.origins:
            return max(b - a + 1 for a, b in self.origins)
        return self.lane.count if self.lane else self.high - self.low + 1

    @property
    def typ(self):
        return f"memref<{self.size}xi8>"

    def declaration(self, image, state, padding=(), *, public=False, defer_constants=False):
        step = self.lane.step if self.lane else 1
        lo, hi = self.origins[state] if self.origins else (self.low, self.high)
        if self.lane and self.lane.points:
            data = bytes(image[i] for i in self.lane.points)
        else:
            data = bytes(image[lo : hi + 1 : step]).ljust(self.size, b"\0")
        if padding:
            data = bytearray(data)
            for start, last in padding:
                a, b = max(lo, start), min(hi, last)
                if a <= b:
                    data[a - lo : b - lo + 1] = bytes(b - a + 1)
        const = "" if defer_constants else "constant "
        if self.origins:
            yield f'memref.global "private" {const}@{self.origin} : memref<1xi16> = dense<{lo}>'

        if self.writable:
            const = ""
        visibility = "" if public else '"private" '
        yield (
            f"memref.global {visibility}{const}@{self.name} : {self.typ} "
            f'= dense<"0x{data.hex()}">'
        )


def _freeze(text, names):
    """Restore read-only declarations after optimizing without initializer folding."""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped.startswith('"memref.global"('):
            continue
        op = mlir.parse(stripped)
        if op.prop("sym_name") in names:
            op.props = "constant, " + op.props
            lines[i] = line.removesuffix(stripped) + mlir.generic(op)
    return "".join(lines)


def _storage(
    intervals,
    reserved,
    stable=False,
    live=None,
    operands=None,
    certified=None,
    extents=(),
    code=None,
):
    """Share bytes across functions and through chains of partial overlaps."""
    out = {}
    groups = portable_storage.components(intervals, stable, operands, certified)
    groups = portable_storage.placed(groups, extents, operands, code)
    for ordinal, (lo, end, runs, ops, lane) in enumerate(groups):
        hi = end - 1
        name = f"memory_{ordinal}" if stable else f"data_{lo:04x}"
        while name in reserved:
            name += "_"
        writable = any(o.name == "memref.store" or o.prop("callee") == "@io_write" for o in ops)
        if any(o.name == "func.call" for o in ops):
            lane = None
        if not writable and live is not None:
            if lane and lane.points:
                writable = live[list(lane.points)].any()
            elif lane:
                writable = live[lo : hi + 1 : lane.step].any()
            else:
                writable = any(live[a:b].any() for a, b in runs)
        obj = Storage(name, lo, hi, writable, lane)
        out.update(dict.fromkeys(ops, obj))
    return out


def _carried(mod, intervals, states, reserved):
    """Export live RAM with no remaining access only when all stores preserve its value."""
    if mod.proof is None or not mod.live.any() or not mod.proof.cells:
        return
    missing = mod.live & ~mod.mem.io
    for runs in intervals.values():
        for lo, stop in runs:
            missing[lo:stop] = False
    for addr in missing.nonzero()[0].tolist():
        values = mod.proof.cells.get(addr, ())
        if len(values) != 1 or any(image[addr] not in values for _, image, _ in states):
            missing[addr] = False
    for low, size in masks.runs(missing):
        name = f"carried_{low:04x}"
        while name in reserved:
            name += "_"
        reserved.add(name)
        yield Storage(name, low, low + size - 1, False)


def _coalesce(mod, grouped, storage):
    """Continue dense row indexing across neighbors sharing a byte selector."""
    owners = {op: f for f in mod.funcs for op in f.walk() if op in storage}

    def selectors(uses):
        return {
            (owners[op].name, pair[1])
            for op in uses
            if op.name in ("memref.store", "memref.load") and (pair := owners[op].byte_index(op))
        }

    ends = {obj.high + 1: obj for obj in grouped if not obj.lane}
    rows = set()
    for row in portable_storage.row_groups(grouped):
        if len(row) != row[0].lane.step and mod.proof is None:
            continue
        previous = ends.get(row[0].low)
        if not previous or previous.size % (row[-1].high - row[0].low + 1):
            continue
        uses = [op for field in row for op in grouped[field]]
        if not selectors(uses).intersection(selectors(grouped[previous])):
            continue
        dense = replace(row[0], high=row[-1].high, lane=None, writable=any(o.writable for o in row))
        for obj in row:
            del grouped[obj]
        grouped[dense] = uses
        storage.update(dict.fromkeys(uses, dense))
        ends[dense.high + 1] = dense
        rows.add(dense)
    return rows


def _clean(op):
    """Drop lift annotations while retaining operation properties and locations."""
    if not op.attrs:
        return op
    if op.name == "func.call" and op.prop("site") and not op.pc:
        site = op.int_prop("site")
        op = replace(op, where=f'"0x{site:x}"({op.where or "unknown"})')
    return replace(op, props=op.props.removesuffix(op.attrs).rstrip(", "), attrs="")


def _projection(f, op, obj):
    """Instance selector expressed in physical element numbers."""
    address = f.address(op)
    if obj.origins or f.kparam is None or f.const_of(address) is not None:
        return None
    vector = f.kvec(address)
    if vector is None:
        return None
    if obj.lane:
        return obj.lane.projection(vector, obj.low)
    return f.kvals if (vector == obj.low + f.kvals).all() else None


def _field_points(obj, ops, owners, mixed, selectors):
    """Dense fields require a direct, unbiased selector covering every element."""
    if obj.lane:
        for op in ops:
            f = owners[op]
            if (
                op not in selectors
                and f.const_of(f.address(op)) is None
                and _projection(f, op, obj) is None
                and not portable_storage.induction(f, op, obj)
            ):
                return ()
        return obj.lane.points or tuple(range(obj.low, obj.high + 1, obj.lane.step))
    seen = set()
    for op in ops:
        if op in mixed or op.name not in ("memref.load", "memref.store"):
            return ()
        ranks = _projection(owners[op], op, obj)
        if ranks is None:
            return ()
        seen.update(ranks)
    if seen != set(range(obj.size)):
        return ()
    return tuple(range(obj.low, obj.high + 1))


def _fields(mod, storage, mixed, selectors=()):
    """Map isolated writable fields referenced only by rank or instance."""
    fields = {}
    if mod.proof is None:
        return fields
    owners = {op: f for f in mod.funcs for op in f.walk() if op in storage}
    groups = defaultdict(list)
    for op, obj in storage.items():
        if obj.writable and (obj.lane or obj.low != obj.high):
            groups[obj].append(op)
    for obj, ops in groups.items():
        points = _field_points(obj, ops, owners, mixed, selectors)
        if not points or (
            mod.insn[list(points)].any() and not mod.operand_cells[list(points)].all()
        ):
            continue
        fields[obj.name] = points
    return fields


def _access(op, obj, fresh, f, tables, selector=None):
    """Compute the object's relative index after machine address wrapping."""
    ops = []

    def value(kind, typ, args=(), inputs=(), props=""):
        result = fresh()
        ops.append(mlir.Op(kind, [result], list(args), props, [], (inputs, (typ,)), where=op.where))
        return result

    def constant(n, typ="i16"):
        return value("arith.constant", typ, props=f"value = {n} : {typ}")

    def binary(kind, left, right, typ="i16"):
        return value("arith." + kind, typ, [left, right], (typ, typ))

    def lookup(values, index, element="i8" if obj.size <= 256 else "i16"):
        name, typ = tables.table(element, values)
        table = value("memref.get_global", typ, props=f"name = @{name}")
        rank = value("memref.load", element, [table, index], (typ, "index"))
        return value("arith.index_castui", "index", [rank], (element,))

    ref = value("memref.get_global", obj.typ, props=f"name = @{obj.name}")
    address = f.address(op)
    idx = op.args[-1]
    if obj.low == obj.high:
        idx = constant(0, "index")
        if f.const_of(address) is None:
            op = replace(op, where=portable_views.located("tables", op))
    elif obj.lane and (fixed := f.const_of(address)) is not None:
        idx = constant(obj.lane.rank(fixed & 0xFFFF, obj.low), "index")
        op = replace(op, where=portable_views.located("tables", op))
    elif selector is not None:
        idx = value("arith.index_castui", "index", [selector], ("i8",))
        op = replace(op, where=portable_views.located("tables", op))
    elif (ranks := _projection(f, op, obj)) is not None:
        idx = value("arith.index_castui", "index", [f.kparam], (f.types[f.kparam],))
        delta = ranks - f.kvals
        if (delta == delta[0]).all():
            if delta[0]:
                idx = binary("addi", idx, constant(int(delta[0]), "index"), "index")
        else:
            values = [0] * (int(f.kvals.max()) + 1)
            for key, rank in zip(f.kvals, ranks, strict=True):
                values[key] = int(rank)
            idx = lookup(values, idx)
        op = replace(op, where=portable_views.located("tables", op))
    elif obj.origins or obj.lane or f.byte_index(op):
        base, offset = (
            f.split(address) if f.types[address] == "i16" and not obj.origins else (0, idx)
        )
        if offset is None:
            idx = constant(obj.lane.rank(base, obj.low), "index")
        else:
            if f.types[offset] != "i16":
                offset = value("arith.index_castui", "i16", [offset], ("index",))
            if obj.origins:
                origin = "memref<1xi16>"
                source = value("memref.get_global", origin, props=f"name = @{obj.origin}")
                low = value("memref.load", "i16", [source, constant(0, "index")], (origin, "index"))
                offset = binary("subi", offset, low)
            elif base != obj.low:
                offset = binary("addi", offset, constant((base - obj.low) & 0xFFFF))
            width = "i16"
            if obj.lane:
                width = obj.lane.width()
                if width == "i8":
                    offset = value("arith.trunci", width, [offset], ("i16",))
                for action, number in obj.lane.operations():
                    offset = binary(action, offset, constant(number, width), width)
            idx = value("arith.index_castui", "index", [offset], (width,))
            if obj.lane and obj.lane.lookup:
                if obj.lane.pages:
                    page = binary("shrui", idx, constant(8, "index"), "index")
                    mapped = lookup(obj.lane.pages, page, "i8")
                    high = binary("shli", mapped, constant(8, "index"), "index")
                    low = binary("andi", idx, constant(255, "index"), "index")
                    idx = binary("ori", high, low, "index")
                idx = lookup(obj.lane.lookup, idx)
            op = replace(op, where=portable_views.located("tables", op))
    elif obj.low:
        idx = binary("subi", idx, constant(obj.low, "index"), "index")
    ins, outs = op.types
    yield from ops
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


def _discarded(name, runs, bus):
    """Preserve volatile bus effects, with no RAM read for an unused result."""
    yield f"func.func private @{name}(%a: i16) -> i8 {{"
    yield from _inside(runs)
    yield "^yes:"
    yield mlir.generic(_host("@io_read", ["%a"], ["%byte"], '"bus"' if bus else ""))
    yield "return %byte : i8"
    yield "^no:"
    yield "%unused = arith.constant 0 : i8"
    yield "return %unused : i8"
    yield "}"


def _dispatch(name, callee, obj, mem, patches=(), bus=False):
    """Resolve a possible device access or constant-byte check inside the module."""
    check = callee == "@codechk"
    write = callee in ("@io_write", "@store")
    args = "%a: i16" + (", %v: i8" if check or write else "")
    result = "" if write else " -> i8"
    yield f"func.func private @{name}({args}){result} {{"
    if callee not in ("@store", "@load"):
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
            yield mlir.generic(_host(callee, ["%a", "%v"], where='"bus"' if bus else ""))
            yield "return"
        else:
            yield mlir.generic(_host(callee, ["%a"], ["%byte"], '"bus"' if bus else ""))
            yield "return %byte : i8"
        yield "^yes:" if check else "^no:"
    for i, patch in enumerate(patches):
        yield f"%at{i} = arith.constant {patch.low} : i16"
        yield f"%patched{i} = arith.cmpi eq, %a, %at{i} : i16"
        yield f"cf.cond_br %patched{i}, ^patch{i}, ^other{i}"
        yield f"^patch{i}:"
        yield f"%cell{i} = memref.get_global @{patch.name} : {patch.typ}"
        yield f"%index{i} = arith.constant 0 : index"
        if write:
            yield f"memref.store %v, %cell{i}[%index{i}] : {patch.typ}"
            yield "return"
        else:
            yield f"%value{i} = memref.load %cell{i}[%index{i}] : {patch.typ}"
            yield f"return %value{i} : i8"
        yield f"^other{i}:"
    yield f"%data = memref.get_global @{obj.name} : {obj.typ}"
    yield f"%base = arith.constant {obj.low} : i16"
    yield "%offset = arith.subi %a, %base : i16"
    index = "%offset"
    if obj.lane:
        assert not obj.lane.lookup
        for i, (action, number) in enumerate(obj.lane.operations()):
            yield f"%factor{i} = arith.constant {number} : i16"
            yield f"%rank{i} = arith.{action} {index}, %factor{i} : i16"
            index = f"%rank{i}"
    yield f"%i = arith.index_castui {index} : i16 to index"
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


def _runs(rows):
    """Group identical sequences of effects at consecutive addresses."""
    groups = [
        (address, tuple((v if w else None) for _, v, w in group))
        for address, group in groupby(rows, key=lambda r: r[0])
    ]
    i = 0
    while i < len(groups):
        start, effects = groups[i]
        stop = i + 1
        if stop < len(groups):
            step = groups[stop][0] - start
            while (
                stop < len(groups)
                and abs(step) == 1
                and groups[stop] == (start + (stop - i) * step, effects)
            ):
                stop += 1
        yield start, groups[stop - 1][0], effects
        i = stop


def _prologue(name, rows):
    yield f"func.func @{name}() {{"
    for i, (first, last, effects) in enumerate(_runs(rows)):
        yield f"%start{i} = arith.constant {first} : i16"
        addr = f"%start{i}"
        if first != last:
            yield f"%stop{i} = arith.constant {last} : i16"
            yield f"%step{i} = arith.constant {1 if last>first else -1} : i16"
            yield f"cf.br ^run{i}({addr} : i16)"
            addr = f"%a{i}"
            yield f"^run{i}({addr} : i16):"
        for j, value in enumerate(effects):
            if value is None:
                yield mlir.generic(_host("@io_read", [addr], [f"%r{i}_{j}"]))
            else:
                yield f"%v{i}_{j} = arith.constant {value} : i8"
                yield mlir.generic(_host("@io_write", [addr, f"%v{i}_{j}"]))
        if first != last:
            yield f"%next{i} = arith.addi {addr}, %step{i} : i16"
            yield f"%more{i} = arith.cmpi ne, {addr}, %stop{i} : i16"
            yield f"cf.cond_br %more{i}, ^run{i}(%next{i} : i16), ^end{i}"
            yield f"^end{i}:"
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
    """Keep constant indices on emitted control-flow and call edges even outside a certified run."""
    if pair := f.byte_index(op):
        base, index = pair
        incoming = [(f, branch.args[pos]) for branch, pos, _ in f.arg_src.get(index, ())]
        if f.private and f.arg_block.get(index) is f.blocks[0]:
            pos = [v for v, _ in f.blocks[0].args].index(index)
            incoming.extend((caller, call.args[pos]) for caller, call in f.mod.sites[f.name])
        values = {v for owner, arg in incoming if (v := owner.const_of(arg)) is not None}
        term = op.parent.ops[-1]
        if term.name == "cf.switch" and term.args[0] == index:
            values.update(key for _, _, key in term.edges()[1:])
        for value in sorted(values):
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
            if not certified or mod.mem.io[certified].any():
                mixed[op] = "@io_read" if op.name == "memref.load" else "@io_write"
                if targets := portable_storage.rmw_targets(f, op):
                    ram = [a for a in targets if not mod.mem.io[a]]
                    if ram:
                        return [(ram[0], ram[-1] + 1)]
    elif mod.below.space(mod.copies_of(f.name, op.pc)) in ("ram", "either"):
        start, stop = f.addr_iv(op)
        if mod.mem.vol[start : stop + 1].any():
            certified = mod.certified(f, op)
            if not certified or mod.mem.vol[certified].any():
                raise Unmapped(f"${op.pc:04X} may use RAM below a device no run fact places")
    if mod.proof is None or op in mixed:
        return [(lo, hi + 1)]
    narrowed = portable_storage.narrow(mod, f, op, runs)
    return regions.union([*narrowed, *edges]) if edges else narrowed


def _intervals(mod, mixed):
    for f in mod.funcs:
        for op in f.walk():
            if op.name in ("memref.load", "memref.store") and op.args[-2] != f.symbols:
                bounds = _ram_bounds(mod, f, op, mixed)
                if op.name == "memref.load" and not f.uses.get(op.res[0]):
                    if mixed.pop(op, None):
                        mod.discards.add(op)
                    continue
                yield op, bounds
            elif op.name == "func.call":
                callee = op.prop("callee")
                if callee == "@codechk":
                    lo, hi = f.addr_iv(op)
                    yield op, [(lo, hi + 1)]
                elif callee in ("@io_read", "@io_write"):
                    ram = mod.io_memory(f, op)
                    if ram == []:
                        continue
                    if callee == "@io_read" and mod.discarded(f, op):
                        mod.discards.add(op)
                        continue
                    if ram and mod.proof is not None:
                        yield op, [(lo, hi + 1) for lo, hi in held_runs(ram)]
                    else:
                        lo, hi = (ram[0], ram[-1]) if ram else f.addr_iv(op)
                        yield op, [(lo, hi + 1)]


def _table_limits(f, storage):
    """Match unsigned bounds checks leading directly to a flat indexed access."""
    for block in f.blocks:
        branch = block.ops[-1]
        if branch.name != "cf.cond_br" or f.uses.get(branch.args[0]) != 1:
            continue
        test = f.defining(branch.args[0], "arith.cmpi")
        if not test or test.int_prop("predicate") != 8 or test.types[0][0] != "i8":
            continue
        fail, passed = map(f.block_of.__getitem__, branch.succs)
        limit = f.const_of(test.args[1])
        if limit is None or not f.traps(fail):
            continue
        for op in passed.ops:
            if op.name.startswith("arith.") or op.name == "memref.get_global":
                continue
            obj = storage.get(op)
            if obj and not obj.lane and not obj.origins and op.pc == test.pc:
                pair = f.byte_index(op)
                if pair and pair[1] == test.args[0] and obj.low <= pair[0] <= obj.high:
                    high = obj.high - pair[0]
                    if high < (limit & 255):
                        yield test, high
            break


def _host_args(f, op):
    """Drop address masks only when every possible address already satisfies them."""
    if op.prop("di.bus") and (mask := f.defining(op.args[0], "arith.andi")):
        address, bits = mask.args
        value = f.const_of(bits)
        if value is not None:
            lo, hi = map(int, f.iv_at(address, f.where[id(op)][0].name))
            possible = hi | ((1 << (hi ^ lo).bit_length()) - 1)
            if not possible & ~value:
                return [address, *op.args[1:]]
    return op.args


def _function(f, storage, tables, dispatch, views, selectors):
    fresh = (f"%local{i}" for i in count() if f"%local{i}" not in f.types).__next__

    limits = dict(_table_limits(f, storage)) if f.mod.proof else {}
    prefixes = defaultdict(list)
    ranks = {}
    for op in f.walk():
        pair = selectors.get(op)
        if not isinstance(pair, tuple) or pair in ranks:
            continue
        src, lane = pair
        code = prefixes[f.arg_block[src].name]
        for action, n in lane.operations():
            c, dst = fresh(), fresh()
            code.append(mlir.Op("arith.constant", [c], [], f"value = {n} : i8", [], ((), ("i8",))))
            code.append(
                mlir.Op(
                    "arith." + action,
                    [dst],
                    [src, c],
                    "",
                    [],
                    (("i8", "i8"), ("i8",)),
                )
            )
            src = dst
        code[-1].where = '"field_index"'
        ranks[pair] = src

    def lower(op):
        if op in limits:
            bound = fresh()
            yield mlir.Op(
                "arith.constant",
                [bound],
                [],
                f"value = {limits[op]} : i8",
                [],
                ((), ("i8",)),
                where=op.where,
            )
            yield replace(_clean(op), args=[op.args[0], bound])
        elif op.name == "arith.kfam":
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
        elif op.name == "memref.load" and op not in storage:
            return
        elif op in storage and (
            storage[op].lane
            or storage[op].origins
            or f.byte_index(op)
            or _projection(f, op, storage[op]) is not None
        ):
            selector = selectors.get(op)
            yield from _access(op, storage[op], fresh, f, tables, ranks.get(selector, selector))
        elif view := views.lower(f, op, storage.get(op), fresh):
            yield from view
        elif op in storage:
            yield from _access(op, storage[op], fresh, f, tables)
        elif op.name == "func.call" and op.prop("callee") in _HOST:
            where = portable_views.located("bus", op) if op.prop("di.bus") else op.where
            yield _host(op.prop("callee"), _host_args(f, op), op.res, where)
        elif op.name != "memref.get_global":
            yield _clean(op)

    blocks = [
        replace(b, ops=prefixes[b.name] + [x for op in b.ops for x in lower(op)]) for b in f.blocks
    ]
    return mlir.generic(replace(_clean(f.op), regions=[blocks]))


def materialize(mod, states, prologue, *, stable=False, layout=None, preserve_loads=False):
    """Emit and verify a self-contained module per initial state, with ordinary host calls."""
    reserved = {o.prop("sym_name") for o in mod.top.regions[0][0].ops} | {prologue}
    for i, op in enumerate(op for f in mod.funcs for op in f.walk()):
        if op.name in ("arith.ori", "memref.load", "memref.store", "func.call"):
            op.view_id = i
    mixed = {}
    mod.discards = set()
    original = dict(_intervals(mod, mixed))
    parts, intervals = portable_storage.partition_operands(mod, original, mixed)
    operands = mod.operand_cells if mod.proof is not None else None
    certified = portable_storage.certified_points(mod, intervals, mixed)
    for op in parts:
        certified.pop(op, None)
    extents = portable_storage.tables(mod)
    code = None if mod.extents is None else mod.insn
    storage = _storage(intervals, reserved, stable, mod.live, operands, certified, extents, code)
    if parts:
        patched = {storage[u] for op, users in parts.items() if is_write(op) for u in users}
        for op, obj in storage.items():
            if obj in patched:
                storage[op] = replace(obj, writable=True)
    mod.scalar_accesses = {op: tuple(storage[u] for u in users) for op, users in parts.items()}
    grouped = defaultdict(list)
    for op, obj in storage.items():
        grouped[obj].append(op)
    rows = _coalesce(mod, grouped, storage)
    for lane, dense in list(portable_storage.contained(grouped)):
        uses = grouped.pop(lane)
        grouped[dense].extend(uses)
        storage.update(dict.fromkeys(uses, dense))
    states = list(states)
    mod.slices = {}
    mod.table_accesses = {}
    selectors = {}
    if mod.proof is not None:
        for f in mod.funcs:
            for value, lane, ops in portable_storage.field_indices(f, storage, mixed, intervals):
                selectors.update(dict.fromkeys(ops, (value, lane)))
            for op in f.walk():
                obj = storage.get(op)
                if obj and op.name in ("memref.load", "memref.store"):
                    if (
                        obj.lane
                        and obj.writable
                        and op not in mixed
                        and (rank := portable_storage.selector(f, op, obj, intervals))
                    ):
                        selectors[op] = rank
                    mod.table_accesses[op.view_id] = (
                        op.name == "memref.store",
                        tuple(mod.copies_of(f.name, op.pc)),
                    )
                if (
                    obj is None
                    or obj.lane
                    or obj.low == obj.high
                    or op in mixed
                    or op.name == "func.call"
                ):
                    continue
                pair = f.byte_index(op)
                if pair and obj.low <= pair[0] <= obj.high and pair[0] + 255 <= 0xFFFF:
                    mod.slices[op.view_id] = pair[0], tuple((a, b - 1) for a, b in intervals[op])
    isolated = sorted(
        obj.low
        for obj in grouped
        if operands is not None and obj.low == obj.high and (obj.writable or operands[obj.low])
    )
    mod.padding = {
        obj.name: pad
        for obj, ops in grouped.items()
        if mod.proof is not None
        and not any(op in mixed for op in ops)
        and (pad := portable_storage.padding(obj, ops, intervals, obj in rows, isolated))
    }
    mod.windows = {}
    mod.window_origins = {}
    for obj, ranges in portable_storage.windows(mod, intervals, grouped).items():
        if any(op in mixed or op in parts for op in grouped[obj]):
            continue
        origin = obj.name + "_base"
        while origin in reserved:
            origin += "_"
        reserved.add(origin)
        mod.window_origins[obj.name] = origin
        mod.windows[obj.name] = {
            state[0]: bounds for state, bounds in zip(states, ranges, strict=True)
        }
        for op in grouped[obj]:
            mod.slices.pop(op.view_id, None)
        storage.update(dict.fromkeys(grouped[obj], replace(obj, origins=ranges, origin=origin)))
    if layout is not None:
        layout.bind(mod, storage, reserved)
    mod.storage, mod.intervals, mod.mixed = storage, original, mixed
    mod.backing_intervals = intervals
    mod.carried = tuple(_carried(mod, intervals, states, reserved))
    objects = [*dict.fromkeys(storage.values()), *mod.carried]
    mod.allocations = {obj.name: (obj.low, obj.high) for obj in objects}
    members = tuple(obj.name for obj in objects if obj.writable)
    mod.group_state = members if mod.proof is not None and len(members) > 1 else ()
    mod.strides = {obj.name: obj.lane.step for obj in objects if obj.lane and obj.lane.step}
    mod.indices = {obj.name: obj.lane.points for obj in objects if obj.lane and obj.lane.points}
    mod.fields = _fields(mod, storage, mixed, selectors)
    mod.scalars = {
        obj.name: obj.low for obj in objects if obj.low == obj.high and mod.proof is not None
    }
    mod.smc_operands = portable_storage.operand_counts(mod, original, mixed)
    tables = portable_tables.Tables(reserved=reserved)
    dispatch, helpers = {}, {}
    mod.volatile_readers = {}
    for bus in sorted({bool(op.prop("di.bus")) for op in mod.discards}):
        name = "read_bus_window" if bus else "read_volatile_window"
        while name in reserved:
            name += "_"
        reserved.add(name)
        mod.volatile_readers[bus] = name
    for op in mod.discards:
        dispatch[op] = mod.volatile_readers[bool(op.prop("di.bus"))]
    for op, obj in storage.items():
        patches = mod.scalar_accesses.get(op, ())
        if not patches and op not in mixed and op.name != "func.call":
            continue
        callee = (
            mixed.get(op)
            or op.prop("callee")
            or ("@load" if op.name == "memref.load" else "@store")
        )
        key = callee, obj, patches, bool(op.prop("di.bus"))
        if key not in helpers:
            name = f"{obj.name}_{callee[1:]}"
            while name in reserved:
                name += "_"
            helpers[key] = name
            reserved.add(name)
        dispatch[op] = helpers[key]
    views = portable_views.Views(reserved)
    functions = [_function(f, storage, tables, dispatch, views, selectors) for f in mod.funcs]
    body = [mlir.generic(o) for o in tables.globals]
    body.extend(views.definitions())
    mod.helper_parameters = views.parameters
    for bus, name in mod.volatile_readers.items():
        body.extend(_discarded(name, masks.runs(mod.mem.io), bus))
        mod.helper_parameters[name] = ("address",)
    for (callee, obj, patches, bus), name in helpers.items():
        body.extend(_dispatch(name, callee, obj, mod.mem, patches, bus))
        mod.helper_parameters[name] = (
            ("address",) if callee in ("@io_read", "@load") else ("address", "value")
        )
    # A constant global can fold into an instruction even when its initializer varies.
    readonly = set()
    defer = preserve_loads or mod.proof is None or len(states) > 1
    if defer:
        readonly.update(obj.name for obj in objects if not obj.writable)
        readonly.update(obj.origin for obj in objects if obj.origin)
    else:
        # Keep the promoted operand itself as evidence of a certified instruction fetch.
        readonly.update(
            obj.name
            for obj in objects
            if not obj.writable
            and obj.name in mod.scalars
            and mod.operand_cells[obj.low]
            and obj.low in (mod.proof.fetches or {})
        )
    stage = ("mlir-opt", MLIR.module("canonicalize", "cse", "symbol-dce"), *PRINT)
    modules = []
    for state, (label, image, rows) in enumerate(states):
        lines = ["module {"]
        lines.extend(_declarations())
        lines.extend(
            line
            for obj in objects
            for line in obj.declaration(
                image,
                state,
                mod.padding.get(obj.name, ()),
                public=mod.proof is not None and (obj.writable or obj in mod.carried),
                defer_constants=defer or obj.name in readonly,
            )
        )
        lines.extend(body)
        lines.extend(functions)
        if prologue is not None:
            lines.extend(_prologue(prologue, rows))
        lines.append("}")
        text = mod.tools.stream([stage], "\n".join(lines), timeout=None)
        if readonly:
            text = _freeze(text, readonly)
        modules.append(
            {"state": label, "module": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}
        )
    return modules

"""Physical storage and register-access evidence for standalone lowered programs."""

from collections import Counter, defaultdict

from deity_informant_6502.call_layout import PUSHES, STACK, STACK_OPS
from deity_informant_6502.isa import addressing
from deity_informant_analysis import masks

from . import (
    portable_operands,
    portable_preserved,
    portable_records,
    portable_roles,
    portable_storage,
    regions,
)
from .emit import SCRATCH
from .func import is_write


def banks(model):
    """Device windows with a named register at their origin, narrowest first."""
    if model is None or not model.names:
        return ()
    ranges = {(a, a, n) for primary, n, extra in model.extra_banks for a in (primary, extra)}
    for low, stop, step, *home in model.mirrors:
        base = home[0] if home else low
        ranges.update(((base, base, step), (low, base, stop - low)))
    found = []
    for low, base, size in ranges:
        if (reg := model.names(base)) and reg.addr == base:
            name = reg.name.partition("_")[0]
            found.append((size, low, name))
    return tuple(sorted(found))


def _register(program, addresses, interval):
    """Prove a common field or bank; a mirror is never a canonical singleton."""
    if not program.names:
        return "raw", None
    low, high = (min(addresses), max(addresses)) if addresses else interval
    if low == high and (reg := program.names(low)) and reg.addr == low:
        return ("group" if reg.index is not None else "named"), reg.name
    if addresses:
        regs = [program.names(a) for a in addresses]
        if all(
            r and r.addr == a and r.index is not None and r._replace(index=regs[0].index) == regs[0]
            for a, r in zip(addresses, regs)
        ):
            return "field", regs[0].name
    for width, base, name in program.banks:
        if base <= low <= high < base + width:
            return "bank", name
    return "raw", None


def _targets(f, op):
    """Exact machine targets intersected with the address range of each copy."""
    mod = f.mod
    if (k := f.const_of(f.address(op))) is not None:
        return (k & 65535,)
    if (
        op.name == "memref.load"
        and (obj := mod.storage.get(op))
        and obj.lane
        and mod.instruction_cells[obj.low]
    ):
        vector = f.kvec(f.address(op))
        if vector is not None and obj.lane.projection(vector, obj.low) is not None:
            return tuple(sorted(set(map(int, vector))))
    write = is_write(op)
    known = tuple(
        sorted(
            {
                int(a)
                for pc, (lo, hi) in mod.copy_ivs(f, op)
                for a in mod.path_accesses.get((pc, write), ())
                if lo <= a <= hi
            }
        )
    )

    return known or tuple(portable_storage.rmw_targets(f, op) or ())


def _emitted(mod, sites):
    """Index surviving lowered operations with machine PCs, including shared tail calls."""
    kept = defaultdict(set)
    if sites is not None:
        for i in sites.order:
            rec = mod.marks.recs[i]
            if rec[0] == "pc":
                _, name, _, _, ops = rec
                for op in ops:
                    kept[name, op.pc].add(
                        (op.prop("callee") or op.name).replace("@io_bus_", "@io_")
                    )
            elif rec[0] == "check":
                _, _, op, name, _ = rec
                kept[name, op.pc].add(op.prop("callee"))
    return kept


def _collect(mod, program, sites):
    owners, accesses, io = defaultdict(set), defaultdict(list), []
    guards = [(int(a), int(a + n)) for a, n in masks.runs(mod.mem.io)] if mod.discards else []
    kept = _emitted(mod, sites)
    shared = {
        (pc, call): name
        for (name, pc), calls in kept.items()
        if name not in mod.by_name
        for call in calls
    }
    seen = set()
    for f in mod.funcs:
        for op in f.walk():
            obj = mod.storage.get(op)
            call = "@io_read" if op in mod.discards else mod.mixed.get(op) or op.prop("callee")
            if obj is None and call not in ("@io_write", "@io_read"):
                continue
            emitted = kept.get((f.name, op.pc))
            if sites and op.pc and not emitted and (op.pc, call) not in shared:
                continue
            targets = _targets(f, op)
            if obj is not None:
                objects = (obj, *mod.scalar_accesses.get(op, ()))
                for member in objects:
                    owners[member.name].add(f.name)
                accesses[f].append(
                    (op, tuple(a for a in targets if any(m.low <= a <= m.high for m in objects)))
                )
            if call not in ("@io_write", "@io_read"):
                continue
            name = shared.get((op.pc, call), f.name)
            if name != f.name:
                if name in seen:
                    continue
                seen.add(name)
            device = tuple(a for a in targets if mod.mem.io[a])
            form, group = _register(program, device, f.addr_iv(op))
            if op in mod.discards:
                form, group = "volatile_window", mod.volatile_readers[bool(op.prop("di.bus"))]
            io.append(
                {
                    "function": name,
                    "operation": call[1:],
                    "access_role": "bus" if op.prop("di.bus") else "data",
                    "form": form,
                    "group": group,
                    "pcs": mod.copies_of(f.name, op.pc),
                    "targets": () if op in mod.discards else device,
                    "windows": guards if op in mod.discards else [],
                }
            )
    return owners, accesses, io


def _evidence(mod, program):
    sites = defaultdict(set)
    for (pc, write), targets in mod.path_accesses.items():
        mode = addressing(program.image[pc]).mode if pc in program.starts else "unknown"
        row = (int(pc), "write" if write else "read", len(targets) > 1, mode)
        for a in targets:
            sites[int(a)].add(row)
    return sites, set(mod.paths.scratch) if mod.paths else set()


def _signature(row):
    sites = row["sites"]
    owners = len(row["functions"])
    return "/".join(
        [
            row["kind"],
            row["lifetime"],
            "+".join(row["roles"]) or "unclassified",
            "shared" if owners > 1 else "single" if owners else "indirect-or-unused",
            "multi-address" if any(s[2] for s in sites) else "fixed" if sites else "no-sites",
            "+".join(sorted({s[1] for s in sites})) or "none",
        ]
    )


def _row(obj, state, mod):
    kind = "scalar" if obj.name in mod.scalars else "field" if obj.name in mod.fields else "region"
    lo, hi = mod.windows[obj.name][state] if obj.origins else (obj.low, obj.high)
    row = {
        "kind": kind,
        "address": lo,
        "bytes": obj.size,
        "mutable": bool(obj.writable),
        "backing": obj.name,
        "offset": 0,
        "static": False,
    }
    if padding := mod.padding.get(obj.name):
        row["padding"] = padding
    if obj.lane:
        row["addresses"] = list(obj.lane.points or range(lo, hi + 1, obj.lane.step))
    if obj.origins:
        row["runs"] = [[lo, hi + 1]]
    return row


def _describe(row, evidence, roles, owners):
    sites, scratch = evidence
    addresses = row.get("addresses", range(row["address"], row["address"] + row["bytes"]))
    used, temps, by_role = set(), [], defaultdict(list)
    padding = {a for lo, hi in row.get("padding", ()) for a in range(lo, hi + 1)}
    for a in addresses:
        if a in padding:
            continue
        used.update(sites.get(a, ()))
        for role in roles.get(a, ()):
            by_role[role].append(a)
        if a in scratch:
            temps.append(a)
    row.update(
        roles=sorted(by_role),
        role_addresses=dict(by_role),
        sites=sorted(used),
        lifetime="scratch" if len(temps) == row["bytes"] else "mixed" if temps else "unknown",
        scratch=temps,
        functions=sorted(owners),
    )


def _state(members):
    """Public byte members occupy declaration-order offsets in the state structure."""
    offset, addresses = 0, defaultdict(set)
    for row in members:
        row.update(backing="mlir_state", offset=offset, view=row["kind"], kind="field")
        offset += row["bytes"]
        for role, values in row["role_addresses"].items():
            addresses[role].update(values)
    scratch = sorted({a for r in members for a in r["scratch"]})
    return {
        "kind": "struct",
        "mutable": True,
        "backing": "mlir_state",
        "bytes": offset,
        "address": None,
        "offset": 0,
        "static": False,
        "roles": sorted({role for r in members for role in r["roles"]}),
        "stack_sites": sorted({pc for r in members for pc in r.get("stack_sites", ())}),
        "role_addresses": {role: sorted(values) for role, values in addresses.items()},
        "sites": sorted({s for r in members for s in r["sites"]}),
        "functions": sorted({f for r in members for f in r["functions"]}),
        "scratch": scratch,
        "lifetime": "scratch" if len(scratch) == offset else "mixed" if scratch else "unknown",
    }


def _stacks(mod, accesses):
    """A dedicated stack page indexed by the byte of a stack instruction."""
    sites = defaultdict(set)
    for fn, rows in accesses.items():
        for op, _ in rows:
            obj = mod.storage[op]
            if (obj.low, obj.high) != (STACK.start, STACK.stop - 1) or op.name not in (
                "memref.load",
                "memref.store",
            ):
                continue
            address = fn.address(op)
            addition = fn.defining(address, "arith.ori", "arith.addi")
            if not addition:
                continue
            for x, y in (addition.args, reversed(addition.args)):
                if (
                    fn.const_of(y) != STACK.start
                    or not (ext := fn.defining(x, "arith.extui"))
                    or fn.types[ext.args[0]] != "i8"
                ):
                    continue
                pcs = mod.copies_of(fn.name, op.pc)
                opcodes = PUSHES if is_write(op) else STACK_OPS - PUSHES
                if all(
                    pc is not None and pc not in mod.opcodes and mod.mem.image[pc] in opcodes
                    for pc in pcs
                ):
                    sites[obj.name].update(pcs)
    return sites


def _layout(mod, state, owners, evidence, roles, signatures, stacks):
    rows, mutable = {}, []
    bounds = defaultdict(list)
    for op, obj in mod.storage.items():
        if not obj.lane and not obj.origins:
            bounds[obj.name].extend(mod.backing_intervals[op])
    for obj in dict.fromkeys(mod.storage.values()):
        row = rows[obj.name] = _row(obj, state, mod)
        if obj.name in bounds:
            row["access_runs"] = regions.union(bounds[obj.name])
        if row["mutable"]:
            mutable.append(row)
            _describe(row, evidence, roles, owners[obj.name])
            if sites := stacks.get(obj.name):
                row["stack_sites"] = sorted(sites)
                row["roles"] = sorted(set(row["roles"]) | {"stack"})
            signatures.add(_signature(row))
            modes = sorted({site[3] for site in row["sites"]})
            if modes:
                signatures.add(f"modes/{row['kind']}/{row['lifetime']}/" + "+".join(modes))
    for obj in mod.carried:
        row = rows[obj.name] = _row(obj, state, mod)
        row["runs"] = [[obj.low, obj.high + 1]]
        held = {a: ("constant_state",) for a in range(obj.low, obj.high + 1)}
        _describe(row, evidence, held, ())
        row["lifetime"] = "carried"
        signatures.add(_signature(row))
    unclassified = [r["backing"] for r in mutable if not r["roles"]]
    if mod.group_state and len(mutable) > 1:
        rows["mlir_state"] = _state(mutable)
        mutable = [rows["mlir_state"]]
        signatures.add(_signature(mutable[0]))
    return {
        "state": state,
        "storage": rows,
        "mutable_bytes": sum(r["bytes"] for r in mutable),
        "mutable_globals": len(mutable),
        "unclassified": unclassified,
    }


def _slot(fn, op, targets):
    """Separate pointer and data bytes only if every folded copy agrees."""
    mod = fn.mod
    if is_write(op):
        return "data"
    names = set()
    for pc, (lo, hi) in mod.copy_ivs(fn, op):
        if not mod.access.indirect(pc):
            names.add("data")
            continue
        if not mod.proof or not mod.proof.slots:
            return "unknown"
        last = mod.access.last_slots(mod.proof).get((pc, False), -1)
        for i in range(last + 1):
            at = mod.proof.slots.get((pc, False, i), ())
            if any(lo <= a <= hi and a in targets for a in at):
                names.add((mod.access.slot(pc, i) or "unknown").replace("-", "_"))
    return names.pop() if len(names) == 1 else "unknown"


def _regions(mod, accesses, roles, local):
    for fn, rows in accesses.items():
        for op, at in rows:
            obj = mod.storage[op]
            if obj.name in mod.scalars or obj.name in mod.fields:
                continue
            if op in mod.scalar_accesses:
                at = tuple(a for a in at if obj.low <= a <= obj.high)
            fixed = fn.const_of(fn.address(op))
            index = None
            if fixed is not None:
                index = (
                    obj.lane.rank(fixed & 65535, obj.low) if obj.lane else (fixed & 65535) - obj.low
                )
            origin = {
                "pcs": mod.copies_of(fn.name, op.pc),
                "write": is_write(op),
                "interval": list(fn.addr_iv(op)),
                "slot": _slot(fn, op, set(at)),
                "role": local[op],
                "targets": list(at),
            }
            if origin["pcs"] and all(
                pc is not None and mod.access.indirect(pc) for pc in origin["pcs"]
            ):
                origin.update(indirect=True, view_id=getattr(op, "view_id", None))
            row = {"function": fn.name, "name": obj.name, "index": index, "origins": [origin]}
            known = {roles.get(a) for a in at}
            common = next(iter(known), None) if len(known) == 1 else None
            if common or local[op]:
                row.update(
                    raw=False,
                    region=obj.name,
                    offset=index or 0,
                    indexed=index is None,
                    role=common or local[op],
                    basis="storage" if common else "operation",
                )
            else:
                row.update(
                    raw=True,
                    rejection=(
                        "missing_targets"
                        if not at
                        else "mixed_roles" if len(known) > 1 else "missing_role"
                    ),
                )
            yield row


def _indexed(accesses, changes, evidence, signatures, flows):
    """Group byte-indexed views by their actual constant base, including split writes."""
    grouped = defaultdict(set)
    owners = defaultdict(set)
    roles = defaultdict(lambda: defaultdict(set))
    for change in changes:
        if pair := change["indexed"]:
            for a in change["targets"]:
                roles[pair[0]][a].add(change["role"])
    for fn, rows in accesses.items():
        for op, targets in rows:
            if op.name not in ("memref.load", "memref.store") or not (pair := fn.byte_index(op)):
                continue
            base = pair[0]
            if base not in roles:
                continue
            grouped[base].update(targets)
            owners[base].add(fn.name)
            if op in fn.mod.scalar_accesses:
                for a in targets:
                    if a in flows:
                        roles[base][a].add(flows[a])
    for base, by_addr in sorted(roles.items()):
        targets = grouped[base]
        row = {
            "kind": "object",
            "address": base,
            "addresses": sorted(targets),
            "bytes": len(targets),
        }
        _describe(row, evidence, by_addr, owners[base])
        signatures.add(_signature(row))
        modes = sorted({s[3] for s in row["sites"]})
        if modes:
            signatures.add(f"modes/object/{row['lifetime']}/" + "+".join(modes))
        yield row


def report(mod, program, info, *, sites=None):
    """One physical layout per state and shared operation evidence for executable code."""
    owners, accesses, io = _collect(mod, program, sites)
    roles, local, selectors, operands = portable_roles.classify(mod, accesses)
    uses = list(_regions(mod, accesses, roles, local))
    signatures = {"io/" + r["form"] for r in io}
    signatures.update("region/rejected/" + r["rejection"] for r in uses if r["raw"])
    scratch = [a - SCRATCH for a in mod.regfile if a >= SCRATCH]
    if scratch:
        signatures.add("ssa/scratch")
    if any(len(f.results()) > 1 for f in mod.funcs):
        signatures.add("ssa/multi_result")
    evidence = _evidence(mod, program)
    stacks = _stacks(mod, accesses)
    changes = list(portable_roles.movements(accesses, selectors))
    combined = defaultdict(set)
    for addr, value in roles.items():
        combined[addr].add(value)
    for addr, value in portable_preserved.roles(mod, owners).items():
        if not combined[addr] or combined[addr] == {"literal_store"}:
            combined[addr].add(value)
    for change in changes:
        for addr in change["targets"]:
            combined[addr].add(change["role"])
    layouts = [
        _layout(mod, s, owners, evidence, combined, signatures, stacks) for s in info["headers"]
    ]
    return {
        "schema": 1,
        "layouts": layouts,
        "ssa_scratch": scratch,
        "frame_scratch": [],
        "movement_candidates": sum(
            op.name == "memref.store" and bool(targets)
            for rows in accesses.values()
            for op, targets in rows
        ),
        "movements": changes,
        "operand_sinks": operands,
        "store_only_operands": portable_roles.store_only(mod, operands, accesses),
        "indexed_objects": list(_indexed(accesses, changes, evidence, signatures, roles)),
        "io": io,
        "region_uses": uses,
        "helpers": sorted({name for name, _ in _emitted(mod, sites) if name not in mod.by_name}),
        "signatures": sorted(signatures),
    }


def _view_role(values, write):
    """Prefer the destination of a read to a copy of its value."""
    if write:
        return next(iter(values)) if len(values) == 1 and "literal" not in values else None
    for role in ("pointer", "io_selector", "selector", "io_data", "predicate"):
        if role in values:
            return role
    return None


def _storage_role(changes, common):
    """Choose a consistent update or read role across the referenced bytes."""
    if len(changes) > 1:
        changes = changes - {"latch"}
    if len(changes) == 1:
        return next(iter(changes))
    if len(common) == 1:
        return next(iter(common))
    return None


def _views(mod, accesses, layout, labels, anchors):
    """Role-qualified names for flat storage with exact fixed or byte-indexed bases."""
    roles, _, selectors, _ = portable_roles.classify(mod, accesses, label=_view_role)
    movements = defaultdict(set)
    for change in portable_roles.movements(accesses, selectors):
        for addr in change["targets"]:
            movements[addr].add(change["role"])
    shared = {
        cell.low for op, cells in mod.scalar_accesses.items() if not is_write(op) for cell in cells
    }
    grouped = defaultdict(set)
    for fn, rows in accesses.items():
        for op, targets in rows:
            obj = mod.storage[op]
            if obj.lane:
                points = obj.lane.points or range(obj.low, obj.high + 1, obj.lane.step)
                if all(mod.instruction_cells[a] for a in points):
                    grouped[obj, obj.low].update(points)
                continue
            if obj.origins or not targets:
                continue
            if obj.size == 1:
                base = obj.low
            elif pair := fn.byte_index(op):
                base = pair[0]
            else:
                if is_write(op) and len(targets) == 1:
                    addr = targets[0]
                    fixed = _storage_role(movements[addr], {roles.get(addr)})
                    if fixed and fixed != "io_data":
                        anchors[op] = fixed
                continue
            if obj.low <= base <= obj.high:
                grouped[obj, base].update(targets)
    tables = portable_storage.tables(mod)
    for (obj, base), cells in grouped.items():
        # An access is named for the table it indexes, wherever a run takes it past the end.
        own = [(a, b) for a, b in tables if a <= base < b]
        cells = {c for c in cells if any(a <= c < b for a, b in own)} or cells
        if layout is not None:
            if obj.name in layout.storage.values():
                continue
            if name := layout.view(base, cells):
                yield (obj.name, int(base - obj.low)), name, name, ()
                continue
        changes = set.intersection(*(movements[a] for a in cells))
        role = _storage_role(changes, {roles.get(a) for a in cells})
        if obj.size == 1 and base in shared:
            role = "shared_operand"
        elif not role:
            role = ("global" if obj.size == 1 else "state") if obj.writable else "table"
        key = obj.name, int(base - obj.low)
        role = labels.get(key, role)
        weak = role in ("global", "state", "table", "io_data")
        points = ()
        if obj.lane and (weak or role in ("parameter", "computed", "indexed", "latch", "flag")):
            points = cells
        elif weak and obj.size == 1 and (obj.writable or mod.instruction_cells[base]):
            points = (base,)
        yield key, f"{role}_{base:04x}", None if weak or points else role, points


def semantics(mod, program, layout=None):
    """Pass names for canonical addresses and logical views without moving storage."""
    from deity_informant_emitc import Flow, Semantics  # pylint: disable=import-outside-toplevel

    addresses, outputs, views, records = {}, {}, {}, {}
    if program.names:
        for addr in mod.mem.io.nonzero()[0].tolist():
            if (reg := program.names(addr)) and reg.addr == addr:
                addresses[addr] = reg.name if reg.index is None else f"{reg.name}{reg.index}"
                outputs[addr] = reg.name.lower()
    counts = Counter(addresses.values())
    addresses = {a: name for a, name in addresses.items() if counts[name] == 1}
    if mod.proof:
        owners, accesses, _ = _collect(mod, program, None)
        if layout is not None:
            layout.taken.update(addresses.values())
        sources = portable_records.destinations(mod, program, _targets)
        labels, records = portable_records.recover(mod, accesses, sources, layout)
        preserved = portable_preserved.roles(mod, owners)
        candidates, roles = {}, {}
        for key, name, role, points in _views(mod, accesses, layout, labels, roles):
            if key[0] in records:
                continue
            views[key] = name
            if points:
                candidates[key] = points
            elif role:
                roles[key] = role
        for obj, addr in mod.scalars.items():
            key = obj, 0
            if key not in candidates:
                continue
            reg = program.names(addr) if program.names else None
            if reg and reg.fixed and reg.addr == addr and not mod.instruction_cells[addr]:
                roles[key] = reg.name.lower()
                views[key] = f"{roles[key]}_{addr:04x}"
                del candidates[key]
            elif addr in preserved:
                roles[key] = preserved[addr]
        if layout:
            roles.update({(name, 0): name for name in layout.storage.values()})
        roles.update(portable_operands.recover(mod, program, roles, candidates, _targets))
        for key, points in candidates.items():
            if key in roles:
                views[key] = f"{roles[key]}_{min(points):04x}"
    flow = Flow()
    if addresses:
        flow.outputs["io_write", 0, 1] = {a: outputs[a] for a in addresses}
    if layout is not None:
        flow.storage.update(layout.storage.values())
        flow.views.update(layout.views)
    return Semantics(
        {(call, 0): addresses for call in ("io_read", "io_write", "io_bus_read", "io_bus_write")},
        views,
        records,
        flow=flow,
    )

"""Partition executable MLIR by linkage, keeping initialized data with the prologue."""

import warnings
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from deity_informant_emitc import locations as locs
from deity_informant_emitc import Options, emit

from . import (
    mlir,
    portable_devices,
    portable_names,
    portable_shifts,
    portable_tails,
    portable_words,
    units,
    relocations,
)

_STATE = object()


def _export(op):
    """Give a definition external linkage for sibling translation units."""
    return replace(op, props=op.props.replace(', sym_visibility = "private"', ""))


def _declaration(op):
    if op.name == "func.func":
        props = _export(op).props + ', sym_visibility = "private"'
        return replace(op, props=props, regions=[[]])
    constant = "constant, " if op.prop("constant") is not None else ""
    props = f'{constant}sym_name = "{op.prop("sym_name")}", type = {op.prop("type")}'
    return replace(op, props=props)


def _dependencies(op):
    for block in op.regions[0]:
        for child in block.ops:
            if child.name == "func.call":
                yield child.prop("callee")[1:]
            elif child.name == "memref.get_global":
                yield child.prop("name")[1:]


def _module(ops):
    return "module {\n" + "".join(mlir.generic(op) for op in ops) + "}\n"


def _entry(op):
    """Keep the public accumulator argument and omit unused status inputs."""
    blocks = op.regions[0]
    entry = blocks[0]
    if len(entry.args) != 2:
        return op
    status = entry.args[1][0]
    if any(status in child.args for block in blocks for child in block.ops):
        return op
    props = op.props.replace("function_type = (i8, i8) -> ()", "function_type = (i8) -> ()")
    return replace(op, props=props, regions=[[replace(entry, args=entry.args[:1]), *blocks[1:]]])


def _partition(
    text, entries, init, split, *, relocatable=True, members=(), parameters=None, joins=None
):
    ops = mlir.parse(text).regions[0][0].ops
    proven = portable_words.carry(ops)
    if joins is not None:
        joins.update(proven)
    shifts = portable_shifts.fold(ops)
    if parameters is not None:
        parameters.update(shifts)
    if relocatable:
        ops = relocations.separate(ops, init)
    symbols = {op.prop("sym_name"): op for op in ops}
    for name in entries:
        symbols[name] = _entry(symbols[name])
    calls = {
        name: frozenset(_dependencies(op))
        for name, op in symbols.items()
        if op.name == "func.func" and any(block.ops for block in op.regions[0])
    }
    groups = defaultdict(set)
    reach = (
        units.owners(
            calls,
            entries,
        )
        if split
        else {}
    )
    for name, op in symbols.items():
        if op.name == "memref.global" or name == init:
            groups[_STATE].add(name)
        elif name in calls:
            who = reach.get(name, ())
            groups[next(iter(who), None) if len(who) == 1 else None].add(name)
    external = {
        key: set().union(*(calls.get(n, ()) for n in names)) - names
        for key, names in groups.items()
    }
    for key, dependencies in external.items():
        if key is not _STATE:
            dependencies.update(members)
    exported = set().union(*external.values())
    for key, names in groups.items():
        yield key, list(
            _declaration(op) if name not in names else _export(op) if name in exported else op
            for name, op in symbols.items()
            if name in names or name in external[key]
        )


def _body_key(ops):
    """Compare flat CFGs by definition order, independent of module-wide SSA numbering."""
    for fn in ops:
        if fn.name != "func.func":
            yield mlir.generic(fn)
            continue
        yield mlir.generic(replace(fn, regions=[[]]))
        blocks = fn.regions[0]
        ids = {}
        for block in blocks:
            for name, _ in block.args:
                ids[name] = len(ids)
            for op in block.ops:
                for result in op.res:
                    ids[result] = len(ids)
        for block in blocks:
            yield block.name, tuple(t for _, t in block.args)
            for op in block.ops:
                if op.regions:
                    raise ValueError("expected flat executable MLIR")
                yield (
                    op.name,
                    len(op.res),
                    tuple(ids[arg] for arg in op.args),
                    op.types,
                    op.props,
                    op.attrs,
                    op.succs,
                    op.where,
                )


def _bus_aliases(ops):
    """Expose bus cycles in C while keeping the host ABI of the portable module."""
    bindings = {}
    for fn in ops:
        if fn.name == "func.func":
            for block in fn.regions[0]:
                for op in block.ops:
                    if op.name != "func.call" or not (
                        locs.has(op.where, "bus") or op.where == locs.encode("bus")
                    ):
                        continue
                    host = op.prop("callee")
                    if host in ("@io_read", "@io_write"):
                        alias = host.replace("@io_", "@io_bus_")
                        bindings[host[1:]] = alias[1:]
                        op.props = op.props.replace(host, alias)
    if bindings:
        for fn in tuple(ops):
            if alias := bindings.get(fn.prop("sym_name")):
                ops.append(replace(fn, props=fn.props.replace(fn.prop("sym_name"), alias)))
    return "".join(f"#define {alias} {name}\n" for name, alias in bindings.items())


def compile_units(
    modules,
    entries,
    init,
    header,
    split,
    sites,
    *,
    compact=True,
    preserve_loads=False,
    outline=False,
    semantics=None,
    names=None,
    tables=None,
):
    """Compile one common code body and one header per state. The state unit owns data."""

    relocatable = getattr(sites.mod, "proof", None) is None

    members = getattr(sites.mod, "group_state", ())

    def compile_module(text, *, body=False):
        options = Options(
            scalarize=not relocatable,
            group_state=bool(members),
            preserve_loads=preserve_loads,
            outline=outline is not False,
            shared_only=outline is None,
            reuse_temporaries=False,
            imported_data=body and compact and not split and not relocatable,
        )
        result = emit(text, options=options, semantics=semantics)
        for diagnostic in result.diagnostics:
            warnings.warn(diagnostic, RuntimeWarning, stacklevel=3)
        return result

    code, headers, maps = None, {}, {}
    reference = None
    stem = Path(header).stem
    include = f'#include "{header}"\n'
    parameters = dict(getattr(sites.mod, "helper_parameters", {}))
    joins = set()
    for item in modules:
        groups = dict(
            _partition(
                item["module"],
                entries,
                init,
                split,
                relocatable=relocatable,
                members=members,
                parameters=parameters,
                joins=joins,
            )
        )
        state = groups.pop(_STATE, None)
        headers[item["state"]] = compile_module(_module(state)).source if state else ""
        if code is None:
            code = groups
            continue
        if reference is None:
            reference = {key: list(_body_key(ops)) for key, ops in code.items()}
        if groups.keys() != reference.keys() or any(
            list(_body_key(ops)) != reference[key] for key, ops in groups.items()
        ):
            raise ValueError("initial state changes executable code")
    if not code:
        raise ValueError("no executable code")
    files = {}
    for key, ops in code.items():
        frames = () if relocatable else portable_tails.share(ops, sites)
        prelude = ("" if split else include) + _bus_aliases(ops)
        sites.annotate(ops, frames)
        origins = {}
        if semantics is not None:
            flow = semantics.flow
            if flow is not None:
                local = joins.intersection(op.prop("sym_name") for op in ops) if joins else set()
                flow = replace(flow, weak=set(), origins=set(), joins=local)
            semantics = replace(
                semantics, parameters=parameters.copy(), indexed={}, sinks={}, values={}, flow=flow
            )
            portable_names.hints(ops, entries, semantics, mod=sites.mod)
            origins = portable_devices.recover(ops, semantics, tables, names)
        result = compile_module(_module(ops), body=True)
        suffix = key or "shared"
        if key and key.rstrip("_") in ("state", "shared"):
            suffix += "_"
        name = f"{stem}_{suffix}.c" if split else None
        files[name] = prelude + result.source
        maps[name] = {n + prelude.count("\n"): loc for n, loc in result.source_map.items()}
        if origins:
            for line, labels in maps[name].items():
                maps[name][line] = tuple(
                    v for label in labels for v in origins.get(label, (label,))
                )
        sites.record(name, maps[name])
        for owner, pieces in result.pieces.items():
            sites.pieces.setdefault(owner, []).extend(pieces)
    if split:
        files[f"{stem}_state.c"] = include
    return files, headers, maps

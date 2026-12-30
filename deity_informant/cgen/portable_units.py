"""Partition executable MLIR by linkage, keeping initialized data with the prologue."""

import warnings
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from . import mlir, units
from .program import prologue_name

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


def _partition(text, entries, init, split):
    ops = mlir.parse(text).regions[0][0].ops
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
            [units.Part(None, provides={name}, calls=targets) for name, targets in calls.items()],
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
    exported = set().union(*external.values())
    for key, names in groups.items():
        yield key, _module(
            _declaration(op) if name not in names else _export(op) if name in exported else op
            for name, op in symbols.items()
            if name in names or name in external[key]
        )


def compile_units(modules, entries, init, header, split):
    """Compile one common code body and one header per state. The state unit owns data."""
    from deity_informant_emitc import emit  # pylint: disable=import-outside-toplevel

    def compile_module(text):
        result = emit(text)
        for diagnostic in result.diagnostics:
            warnings.warn(diagnostic, RuntimeWarning, stacklevel=3)
        return result

    code, headers, maps = None, {}, {}
    stem = Path(header).stem
    include = f'#include "{header}"\n'
    for item in modules:
        groups = dict(_partition(item["module"], entries, init, split))
        state = groups.pop(_STATE, None)
        headers[item["state"]] = compile_module(state).source if state else ""
        if code is not None and groups != code:
            raise ValueError("initial state changes executable code")
        code = groups
    if not code:
        raise ValueError("no executable code")
    files = {}
    for key, module in code.items():
        result = compile_module(module)
        suffix = key or "shared"
        if key and key.rstrip("_") in ("state", "shared"):
            suffix += "_"
        name = f"{stem}_{suffix}.c" if split else None
        files[name] = result.source if split else include + result.source
        maps[name] = {n + int(not split): loc for n, loc in result.source_map.items()}
    if split:
        files[f"{stem}_state.c"] = include
    return files if split else files[None], headers, maps


def render_portable(program, header="cgen.h", *, prefix=None, split=False):
    """Return common C, initialized headers by state, and code source maps by filename."""
    from .rendering import portable_modules  # pylint: disable=import-outside-toplevel

    entries = [name for _, name in program.entries]
    return compile_units(
        portable_modules(program, prefix), entries, prologue_name(program), header, split
    )

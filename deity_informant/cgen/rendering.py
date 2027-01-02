"""A lifted :class:`.program.Program` rendered as C: the ``.c``, a ``.h`` per start state, and
what the translation reports of itself."""

from __future__ import annotations

import copy
import itertools
import time
from dataclasses import dataclass

import numpy as np
from deity_informant_analysis import masks
from deity_informant_6502.isa import MODE_LEN, OPCODES
from . import (
    emit,
    folds,
    inventory,
    planner,
    mlir,
    portable,
    portable_cost,
    portable_devices,
    portable_inventory,
    portable_storage,
    portable_units,
    optimizer,
    places,
)
from .access import AccessFacts
from .func import site_pc
from .layout import Layout
from .program import code_facts, layout_facts, prologue_name
from .regions import Memory, code_bytes, pointer_pairs
from .scratch import cyclic_scratch, scratch_bytes


def _reads_fixed(image, starts, fixed):
    """The instructions of ``starts`` (in ``image``) whose data operand holds a byte of
    ``fixed``: not a branch, jump or call, whose operand is a target deciding the code."""
    fixed = masks.mask(at=fixed, size=65536)
    out = set()
    for pc in starts:
        mn, mode = OPCODES[image[pc]]
        n = MODE_LEN[mode]
        if (
            mode != "rel"
            and mn not in ("JMP", "JSR")
            and fixed[(pc + np.arange(1, n)) & 0xFFFF].any()
        ):
            out.add(pc)
    return out


def _exit_tests(fn, pcs):
    """The ops of ``fn`` testing a side exit at an instruction of ``pcs``: those of that
    instruction ending in a ``CBRANCH`` to a block that deopts there."""
    blocks = fn["blocks"]
    for ops in (b["ops"] for b in blocks):
        for t, op in enumerate(ops):
            last = blocks[op[3]]["ops"][-1] if op[0] == "CBRANCH" and op[4] in pcs else None
            if last is None or last[0] != "CALLOTHER" or last[2][0] != ["c", op[4], 2]:
                continue
            yield from itertools.takewhile(lambda g, pc=op[4]: g[4] == pc, reversed(ops[:t]))


def _guard_symbols(funcs, pcs):
    """``funcs`` with the byte constants of each side exit's test at an instruction of
    ``pcs`` (:func:`_exit_tests`) made symbols ``["k", j, 1]``, and ``[(pc, value)]`` of the
    symbols: the bounds the lift draws from bytes init leaves constant are named by the
    ``.h``."""
    out = []
    for g in (g for fn in funcs for g in _exit_tests(fn, pcs)):
        for i, v in enumerate(g[2]):
            if v and v[0] == "c" and v[2] == 1:
                g[2][i] = ["k", len(out), 1]
                out.append((g[4], v[1]))
    return out


def dead_pcs(p, funcs):
    """The PCs of the instructions lifted only as another copy of their class ran
    (``class_run``) where the run facts show none of the copies the code serves
    (``copy_pcs``) ran, synthetic runs among them: they never run, so each traps."""
    if p.proof is None or not p.class_run:
        return frozenset()
    rows = {q: row for fn in funcs for row in fn.get("copy_pcs", ()) for q in row if q}
    kept, paths = {pc for pc, _ in p.class_run}, code_facts(p)
    return frozenset(
        pc for pc in kept if not any(paths.ran(q) for q in rows.get(pc, [pc]) if q is not None)
    )


def _held(p, b):
    """The memory ``b`` holding the values init leaves in the bytes it leaves constant."""
    b = np.frombuffer(bytes(b), np.uint8).copy()
    if p.fixed is not None:
        b[p.fixed] = np.frombuffer(p.image, np.uint8)[p.fixed]
    return b


def _memory(p):
    """``(memory, instruction bytes, cells)`` of ``p``: its :class:`.regions.Memory`, and as
    masks the bytes of its instructions and those of them that are variables."""
    insn = code_bytes(p.image, p.starts, p.opcodes)
    code = insn.copy()
    cells = np.zeros_like(code)
    tables = None
    if p.constant is not None:
        constant = masks.mask(at=p.constant, size=65536)
        cells = code & ~constant
        code &= constant
        tables = constant & ~insn
    if p.unrun is not None:
        code |= p.unrun & ~cells
    loaded = p.loaded
    if loaded is None:
        loaded = masks.hull(code)
    pairs = pointer_pairs(p.image, p.starts)
    mem = Memory(
        _held(p, p.image), code, p.volatile, loaded, p.sensitive, pairs, tables, p.written, cells
    )
    if p.below is not None:
        mem.vol &= ~p.below.ram
    return mem, insn, cells


def _module(p, top, memory, symbols, regfile):
    """The :class:`.optimizer.Module` of the functions of ``top`` with the facts of ``p``."""
    mem, insn, cells = memory
    mod = optimizer.Module(top, mem)
    mod.proof = p.proof
    if p.proof is not None:
        mod.paths = code_facts(p)
        mod.path_accesses = mod.paths.accesses
    mod.extents = p.extents
    certificates = p.proof.certificates if p.proof is not None else ()
    carried = (a for cert in certificates for a in cert.get("own", {}).get("live", ()))
    mod.live = masks.mask(p.live, at=carried, size=65536)
    mod.insn, mod.fixed = insn, mem.code
    if p.fixed is not None:
        folded = masks.mask(at=p.fixed, size=65536)
        mod.folded = (folded, p.image, folded & insn)
    mod.symbols = symbols
    mod.below = p.below
    if p.init is not None:
        mod.init_stored, mod.starts = p.init_stored, p.init[1].states
        if p.below is not None:
            states = p.init[1].states
            mod.init_stored = p.init_stored | p.below.ram & (
                states != np.frombuffer(p.image, np.uint8)
            ).any(axis=0)
    mod.instruction_cells = cells
    mod.operand_cells = _operands(cells, p.starts)
    if mod.paths is not None:
        mod.operands, fixed = _operand_masks(mod, cells, p.starts)
        mod.folded = (mod.folded[0] | fixed, p.image, mod.folded[2] | fixed)
    # Promotion candidates: the cells and the other variable bytes inside the code span.
    lo, hi = mem.code_span
    mod.cells = cells.copy()
    mod.opcodes = {
        int(a): sorted(v) for a, v in sorted((p.sets or {}).items()) if a in p.starts and cells[a]
    }

    mod.cells[lo:hi] |= ~mem.constant[lo:hi] & ~mem.vol[lo:hi]
    mod.lifted = {f"f{j}": (fn["pc"], list(fn.get("copies", ()))) for j, fn in enumerate(p.funcs)}
    mod.lifted.update({name: (pc, []) for pc, name in p.entries})
    mod.served = {f"f{j}": fn["served"] for j, fn in enumerate(p.funcs) if fn.get("served")}
    mod.copy_pcs = optimizer.CopyRows(
        {
            f"f{j}": {q: pcs for pcs in fn.get("copy_pcs", ()) for q in pcs if q}
            for j, fn in enumerate(p.funcs)
        }
    )
    vars(mod).update(vars(layout_facts(p)))
    mod.regfile = names = [r for r, _ in regfile]
    mod.kpos = names.index(emit.KREG) if emit.KREG in names else None
    return mod


def _operands(cells, starts):
    """Mutable instruction bytes excluding opcode starts, including overlapping code."""
    operands = cells.copy()
    operands[list(starts)] = False
    return operands


def _operand_masks(mod, cells, starts):
    """Operands common to the start states and those the paths only fetch as constants."""
    operands = _operands(cells, starts)
    at = np.flatnonzero(operands)
    if not at.size:
        return operands, operands
    operands[at] &= (mod.starts[:, at] == mod.starts[0, at]).all(axis=0)
    fixed = operands & ~mod.live & ~mod.mem.vol
    fixed[list(set(mod.paths.fetches or ()).union(*mod.path_accesses.values()))] = False
    return operands, fixed


def io_rows(st, k, sensitive):
    """``[(addr, value, write)]``: run ``k`` of init ``st``'s volatile writes and its reads
    of the ``sensitive`` addresses, in order."""
    keep = set(sensitive)
    return [(x, v, w) for x, v, w in st.io[k] if w or x in keep]


@dataclass
class _Prepared:
    mod: optimizer.Module
    states: dict
    funcs: list
    traps: dict
    whys: dict


def _prepare(p, tools, timed):
    """Finish signature pruning before C-specific record renumbering."""
    symbols, funcs = [], p.funcs
    if p.fixed is not None and p.fixed.size:
        funcs = copy.deepcopy(funcs)
        symbols = _guard_symbols(funcs, _reads_fixed(p.image, p.starts, p.fixed))
    memory = _memory(p)
    access = AccessFacts(p.image, p.opcodes, memory[0].pairs)
    scratch = scratch_bytes(p, funcs, access)
    shared = cyclic_scratch(funcs, scratch, access.pairs)
    text, traps, whys, regfile = emit.emit(
        funcs,
        p.entries,
        bool(p.sensitive),
        len(symbols),
        scratch - shared,
        dead_pcs(p, funcs),
        None if p.below is None else (p.below, p.volatile),
    )
    tools = tools or mlir.runner(build=True)
    if tools is None:
        raise RuntimeError(f"needs {', '.join(mlir.TOOLS)} on PATH or Docker")
    top = mlir.optimize(text, tools, emit.procedures(funcs))
    timed("mlir")
    mod = _module(p, top, memory, symbols, regfile)
    mod.access = access
    mod.combine(tools)
    mod.prune()
    if p.init is None:
        states = {None: (0, p.image, None)}
    else:
        st = p.init[1]
        states = {
            a: (k, st.states[k], io_rows(st, k, p.sensitive)) for k, a in enumerate(st.labels)
        }
    return _Prepared(mod, states, funcs, traps, whys)


def _materialize(p, mod, states, *, stable=False, layout=None, preserve_loads=False):
    modules = portable.materialize(
        mod,
        ((key, _held(p, image), rows) for key, (_, image, rows) in states.items()),
        prologue_name(p),
        stable=stable,
        layout=layout,
        preserve_loads=preserve_loads,
    )

    planner.record(modules)
    return modules


def portable_modules(p, tools=None, *, stable=True, layout=None):
    """Emit the initialized MLIR of each state directly, without constructing C syntax."""
    prepared = _prepare(p, tools, lambda _: None)
    names = Layout(layout) if layout is not None else None
    return _materialize(p, prepared.mod, prepared.states, stable=stable, layout=names)


def _incoming(prepared, image, functions):
    """Retain machine sites of surviving callees, including tail-merged transfers."""
    mod = prepared.mod
    incoming = {name: set() for name in functions}
    names = emit.names(prepared.funcs)
    owned, resumes = {}, set()
    for caller, fn in zip(names, prepared.funcs, strict=True):
        pcs = {block["pc"] for block in fn["blocks"]}
        owned[caller] = pcs
        for op in emit.ops(fn):
            if len(op) <= 4 or not op[4]:
                continue
            pcs.add(op[4])
            if op[0] == "CALL":
                mnemonic, mode = OPCODES[image[op[4]]]
                if mnemonic == "JSR":
                    resumes.add((op[4] + MODE_LEN[mode]) & 65535)
                name = names[op[3]]
                if name in functions and mod.sites.get(name):
                    incoming[name].add(op[4])
    if mod.paths is not None:
        targets = {row["entry"]: k for k, row in functions.items() if mod.sites.get(k)}
        for pc, target in mod.paths.edges:
            name = targets.get(target)
            if name is None:
                continue
            mnemonic, mode = OPCODES[image[pc]]
            entered = (
                pc in resumes if mnemonic == "JMP" else (pc + MODE_LEN[mode]) & 65535 == target
            )
            if mnemonic == "JSR" or (entered and pc not in owned.get(name, ())):
                incoming[name].add(pc)
    return incoming


def render(
    p,
    header="cgen.h",
    tools=None,
    lines=False,
    split=False,
    compact=True,
    preserve_loads=False,
    outline=False,
    layout=None,
):
    """Compile standard MLIR into shared C, per-state storage, and execution metadata."""
    times = {}
    start = time.perf_counter()

    def timed(key):
        nonlocal start
        now = time.perf_counter()
        times[key], start = now - start, now

    prepared = _prepare(p, tools, timed)
    mod = prepared.mod
    layout = Layout(layout) if layout is not None else None
    modules = _materialize(
        p, mod, prepared.states, stable=True, layout=layout, preserve_loads=preserve_loads
    )
    timed("lower")
    sites = portable_cost.Sites(mod)
    files, headers, maps = portable_units.compile_units(
        modules,
        [name for _, name in p.entries],
        prologue_name(p),
        header,
        split,
        sites,
        compact=compact,
        outline=outline,
        semantics=portable_inventory.semantics(mod, p, layout),
        names=p.names,
        tables=(
            portable_devices.offsets(
                mod,
                (_held(p, row[1]) for row in prepared.states.values()),
                portable_inventory.access_targets,
            )
            if mod.proof and p.names
            else {}
        ),
        preserve_loads=preserve_loads,
    )
    info = sites.finish(prepared, p, files, maps, lines)
    if layout is not None:
        info["layout"] = {"storage": layout.storage, "views": layout.views}
    timed("emit")
    functions = {
        f.name: {
            "entry": mod.lifted[f.name][0],
            "copies": mod.lifted[f.name][1],
            "index": mod.kpos in f.takes,
        }
        for f in mod.funcs
        if f.name in mod.lifted
    }
    incoming = _incoming(prepared, p.image, functions)
    for name, row in functions.items():
        incoming[name].update(pc for _, op in mod.sites.get(name, ()) if (pc := site_pc(op)))
        row["calls"] = [[pc, row["entry"]] for pc in sorted(incoming[name])]
        if row["copies"] and (pcs := mod.copy_pcs.get(name, {})):
            row["copy_pcs"] = pcs
    for name, pieces in sites.pieces.items():
        if name in functions:
            functions[name]["pieces"] = list(pieces)
    info["provenance"] = {
        "cells": np.flatnonzero(mod.instruction_cells).tolist(),
        "functions": functions,
        "classes": folds.records(
            p.classes, p.proof, None if p.proof is None else code_facts(p), p.synthetic, functions
        ),
    }
    info["regions"] = [(a, b - a + 1) for a, b in mod.allocations.values()]
    info["unbounded"] = p.unbounded()
    if p.widening:
        info["bound_reasons"] = list(p.widening)
    info["jumps"] = p.jumps or {}
    if lines:
        headers = {label: '#line 1 "runtime"\n' + text for label, text in headers.items()}
    info.update(
        certified=None if p.proof is None else p.proof.summary(),
        structure=portable_cost.structure(files, info["provenance"]["classes"]),
        code_span=mod.mem.code_span,
        ptr_sets={pc: sorted(v) for pc, v in (p.ptr_sets or {}).items()},
        unmirrored=inventory.unmirrored(mod.storage, mod.backing_intervals, mod.scalar_accesses),
        unknown_access=portable_storage.unknown_access(mod),
        overruns=(
            [] if mod.extents is None else [r.json() for r in mod.extents.overruns() if r.store]
        ),
        reads=mod.reads(),
        headers=headers,
        times=times,
        memory=mod.allocations,
        strides=mod.strides,
        indices=mod.indices,
        windows=mod.windows,
        window_origins=mod.window_origins,
        table_accesses=mod.table_accesses,
        padding=mod.padding,
        slices=mod.slices,
        state={
            "cells": portable_storage.cell_counts(
                mod, mod.intervals, mod.mixed, mod.instruction_cells
            ),
            "span": portable_storage.cell_counts(
                mod, mod.intervals, mod.mixed, mod.cells & ~mod.instruction_cells
            ),
            "members": mod.group_state,
            "vars": mod.scalars,
            "fields": mod.fields,
            "smc_operands": mod.smc_operands,
            "opcodes": {addr: {"values": values} for addr, values in mod.opcodes.items()},
        },
        idioms={k: mod.idioms[k] for k in ("add", "sub", "shr", "shl", "store")},
    )
    info["places"] = places.table(
        mod, prepared.states, modules, mod.insn, p.proof, places.vectors(p.image, p.starts).tolist()
    )
    if inventory.enabled.get():
        info["inventory"] = inventory.report(mod, p, info, modules, sites)
    return files if split else files[None], next(iter(headers.values())), info


def render_portable(program, header="cgen.h", *, tools=None, split=False, layout=None):
    """Return common C, initialized headers by state, and code source maps by filename."""
    code, _, info = render(program, header, tools, split=split, layout=layout)
    return code, info["headers"], info["source_maps"]

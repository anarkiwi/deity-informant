"""A lifted :class:`.program.Program` rendered as C: the ``.c``, a ``.h`` per start state, and
what the translation reports of itself."""

from __future__ import annotations

import copy
import itertools
import time
from dataclasses import dataclass

import numpy as np
from cloudchaymber import masks
from cloudchaymber.isa import MODE_LEN, OPCODES
from pycparser import c_ast

from . import (
    recurrences,
    representation,
    accessplan,
    addressviews,
    boundary,
    mlirprofile,
    header as storage_header,
    cnodes as cn,
    constructs,
    cost,
    deviceviews,
    emit,
    fixedviews,
    folds,
    frame,
    inventory,
    lookaside,
    mlir,
    packing,
    portable,
    portable_storage,
    playloop,
    printer,
    semantic,
    stateviews,
    traps as trapinfo,
    units,
)
from .access import AccessFacts
from .fields import Fields
from .enums import Enums
from .header import (
    IX,
    block_objects_h,
    displaced_arrays,
    header_text,
    io_h,
    io_rows,
    objects_h,
    overrun_h,
    placed_h,
    pointer_reads,
    rows_h,
    readonly,
    storage_h,
    unplaced,
)
from .layout import Names
from .program import code_facts, layout_facts, prologue_name
from .regions import Memory, code_bytes, pointer_pairs
from .runtime import (
    HELPERS,
    OOB_HELPERS,
    OOB_TRAP,
    access_helpers,
    checked_reader,
    prologue_c,
    runtime_dependencies,
)
from .scratch import cyclic_scratch, scratch_bytes

PROLOGUE = """#include <stdint.h>
#include "{header}"

uint8_t io_read(uint16_t a);
void io_write(uint16_t a, uint8_t v);
__attribute__((noreturn, leaf)) void trap(uint16_t k);
"""


def _register_offsets(named, indices):
    """Share a byte offset table across indexed device fields of the same stride.

    The highest member recorded by deviceplan includes both fixed and indexed uses.
    Power-of-two strides need only a shift.
    """
    tables = {}
    for name in indices:
        reg = named.get(name)
        if reg and reg.stride & (reg.stride - 1) and reg.addr - reg.base < 256:
            tables[reg.stride] = max(tables.get(reg.stride, 0), reg.index)
    return tables


def _hw_defines(named, offsets=None):
    """The ``#define`` of each register name of ``named`` (``devices.Named`` by name): a
    group's as a macro of its item."""
    views = [v for v in named.values() if isinstance(v, deviceviews.DeviceView)]
    out = list(deviceviews.definitions(views))
    for name, r in sorted(named.items()):
        if isinstance(r, deviceviews.DeviceView):
            continue
        if r.index is None:
            out.append(f"#define {name} 0x{r.base:04X}")
        else:
            term = f"{r.stride} * (k)"
            if offsets and r.index <= offsets.get(r.stride, -1):
                term = f"cgen_stride_{r.stride}[k]"
            out.append(f"#define {name}(k) (0x{r.base:04X} + {term})")
    return "\n".join(out)


def _tagged(node, rec):
    """``node`` printing marker record ``rec``."""
    cn.prov(node).rec = rec
    return node


def _reads_fixed(image, starts, fixed):
    """The instructions of ``starts`` (in ``image``) whose data operand holds a byte of
    ``fixed``: not a branch, jump or call, whose operand is a target deciding the code."""
    fixed = masks.mask(at=fixed)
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


@dataclass
class _Text:
    """The C of one translation as :mod:`.units` parts, and what its ``.h`` must give it."""

    parts: list
    #: The names, access helpers and regions the ``.c`` uses.
    used: set
    helpers: set
    regions: list
    #: Per start state the accesses of its runs a header is laid out by; none: laid out whole.
    states: list
    #: The ``.h``'s tables of the bytes no array holds.
    unheld: list
    storage: dict
    fields: Fields
    frozen: set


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
        constant = masks.mask(at=p.constant)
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
    mem.init = bytes(p.image)
    return mem, insn, cells


def _module(p, top, memory, symbols, regfile, *, placed, compact, layout):
    """The :class:`.printer.Module` of the functions of ``top`` with the facts of ``p``."""
    mem, insn, cells = memory
    mod = printer.Module(top, mem)
    mod.compact = compact
    mod.proof, mod.placing = p.proof, placed
    if p.proof is not None:
        mod.paths = code_facts(p)
        mod.path_accesses = mod.paths.accesses
    mod.extents = p.extents
    mod.names, mod.banks = p.names, p.banks
    mod.live = masks.mask(p.live)
    mod.insn, mod.fixed = insn, mem.code
    if p.fixed is not None:
        folded = masks.mask(at=p.fixed)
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
    mod.copy_pcs = printer.CopyRows(
        {
            f"f{j}": {q: pcs for pcs in fn.get("copy_pcs", ()) for q in pcs if q}
            for j, fn in enumerate(p.funcs)
        }
    )
    vars(mod).update(vars(layout_facts(p)))
    mod.regfile = names = [r for r, _ in regfile]
    mod.kpos = names.index(emit.KREG) if emit.KREG in names else None
    if layout is not None:
        mod.locate = layout.locate
    if layout is not None and layout.kinds:
        mod.enums = Enums(layout, mod)
    return mod


def _byte_sources(mod):
    """Physical origins of named state bytes and header constants in this lift."""
    if mod.proof is None:
        return None
    roles = accessplan.roles(mod.transitions | {"accesses": mod.access_roles})
    sources = {
        name: {"value": int(value)} for name, value in mod.konsts.items() if 0 <= value <= 255
    }
    for address in mod.state.scalars:
        sources[mod.var_name(address)] = {"address": int(address), "role": roles.get(address)}
    for name, view in mod.access_aliases.items():
        sources[name] = {"address": view["address"], "role": view["role"]}
        if view["indexed"]:
            sources[name].update(object=name, region=view["region"])
    for address, (name, place, _) in mod.dobjs.items():
        sources[name] = {
            "object": name,
            "region": storage_header._array(place),
            "address": int(address),
        }
    for s, (bases, offsets) in enumerate(mod.state.structs):
        for offset in offsets:
            name = mod.field_name(s, offset)
            sources[name] = {
                "object": name,
                "region": f"V{s}",
                "offset": int(offset),
                "addresses": [(int(a) + int(offset)) & 65535 for a in bases],
            }
    for b, (extents, _) in mod.block_objs.items():
        for j, (start, end) in enumerate(extents):
            if start < end and (b, j) not in mod.bindings:
                name = f"O{b}_{j}"
                sources[name] = {
                    "object": name,
                    "region": f"B{b}",
                    "address": int(start),
                    "length": int(end - start),
                }
    return sources


def _text(p, mod, header):
    """The :class:`_Text` of the structured module ``mod``: the runtime its accesses need, its
    data and its functions."""
    mem, fns = mod.mem, mod.functions()
    if mod.frame:
        frame.scope(fns, {name for _, name in p.entries}, {mod.var_name(a) for a in mod.frame})
    used, helpers = set(mod.uses.symbols), set(mod.uses.helpers)
    var_spans, mapped = mod.var_spans()
    helpers |= ({"oob_rd"} if mod.uses.checked else set()) | ({"cgen_var"} if mapped else set())
    if helpers & {"wr", "oob_wr"}:
        mod.access_roles = playloop.access_roles(mod, dispatched=True)
    if helpers & {"oob_rd", "rd", "codechk"} and mem.held:
        used.add("CODE")
    ram = mod.stored()
    regions = set(mod.uses.regions)
    if helpers & {"rd", "oob_rd"}:
        regions.update(range(len(mem.regions)))
    elif helpers & {"wr", "oob_wr"}:
        regions.update(
            k
            for k, (a, n) in enumerate(mem.regions)
            if ram is None or ram[a : a + n].any() or mod.live[a : a + n].any()
        )
    regions = sorted(regions)
    ram = True if ram is None else ram
    mem.displaced = displaced_arrays(mem, mod, fns)
    accessplan.bind(mod, fns)
    scalars = {mod.var_name(a) for a in mod.state.scalars}
    if not mod.compact:
        recurrences.recover(
            fns,
            scalars,
            mod.access_aliases,
            constants=mod.konsts.keys(),
        )
    pairs = {
        (mod.var_name(a), mod.var_name(b))
        for a, b in mod.mem.pairs.items()
        if a in mod.state.scalars and b in mod.state.scalars
    }
    spans = {f"C{j}": span for j, span in enumerate(mem.held)}
    spans.update({f"R{k}": (org, org + n) for k, (org, n) in enumerate(mem.regions)})
    spans.update(
        {name: spans[a["region"]] for name, a in mod.access_aliases.items() if a.get("absolute")}
    )
    lanes, arrays = fixedviews.bind(
        fns, mod.konsts, spans, mod.access_aliases, scalars, stateviews.word_roles(mod), module=mod
    )
    fns, mod.prov["semantic"] = semantic.recover(
        fns,
        {name for _, name in p.entries},
        pairs,
        mod.access_aliases,
        scalars=scalars,
        result_types=mod.result_types,
        lanes=lanes,
        arrays=addressviews.bind(fns, mod) | arrays,
        byte_sources=_byte_sources(mod),
    )
    used.update(
        x.name
        for fn in fns
        for x in cn.walk(fn)
        if isinstance(x, c_ast.ID) and x.name in semantic.MACROS
    )
    runtime, access = (mod.marks.add(("tag", f)) for f in ("runtime", "access"))
    c = [units.Part((runtime, PROLOGUE.format(header=header)), units.EVERY)]
    if mod.hw_names:
        offsets = {}
        if mod.compact:
            indices = {o.register.name for f in mod.funcs for o in f.io_indices.values()}
            offsets = _register_offsets(mod.hw_names, indices)
        c.append(units.Part((runtime, _hw_defines(mod.hw_names, offsets)), units.EVERY))
        for stride, last in sorted(offsets.items()):
            values = c_ast.InitList([cn.const(i * stride) for i in range(last + 1)])
            table = cn.decl(
                f"cgen_stride_{stride}", "const uint8_t", values, dim=cn.const(last + 1)
            )
            c.append(units.Part(_tagged(table, runtime), units.STATE))
    states = []
    if p.proof is not None and not helpers & packing.FINDERS:
        read = pointer_reads(p)
        mod.whole_views |= unplaced(mod, p.proof, read)
        states = [{**read, **at} for at in p.proof.states]
    mem.searched = mod.searched()
    for b in sorted(mem.blocks_used & mem.searched) if states else ():
        c.append(units.Part((runtime, packing.IX.format(b=b)), units.EVERY))
    c.append(units.Part((runtime, "CGEN_STORAGE"), units.STATE))
    fields = Fields.plan(mod, compact=mod.compact)
    for x in mod.state_c(fields):
        c.append(units.Part(_tagged(x, runtime), units.STATE if x.name else units.HEADER))
    var_at = mod.var_lvalues()
    storage = {} if inventory.enabled.get() else None
    dispatch, unheld = access_helpers(
        mem, helpers, used, var_at, mod.init_stored, ram, storage=storage
    )
    if dispatch:
        given = frozenset(HELPERS) & (
            helpers | {"oob_rd", "oob_wr"} | ({"cgen_var_at"} if mod.var_at else set())
        )

        def runtime_c(ext):
            return "\n".join(
                access_helpers(mem, helpers, set(used), var_at, mod.init_stored, ram, ext)[0]
            )

        protos = tuple(HELPERS[n]() for n in sorted(given))
        c.append(
            units.Part(
                (access, runtime_c),
                units.CODE,
                given,
                frozenset(),
                protos,
                runtime_dependencies(mem, helpers, used, regions),
            )
        )
    c += [units.part(_tagged(x, access)) for x in mod.block_c()]
    c += [
        units.part(_tagged(checked_reader(j, j in var_spans), access))
        for j in sorted(mod.uses.checked)
    ]
    if prologue_name(p) is not None:
        name, _ = p.init
        init_c = "\n".join(prologue_c(name))
        c.append(
            units.Part((mod.marks.add(("tag", "runtime")), init_c), units.CODE, frozenset({name}))
        )
    c += [
        units.part(
            x,
            (
                units.STATE
                if isinstance(x, c_ast.Decl) and not isinstance(x.type, c_ast.FuncDecl)
                else units.CODE
            ),
        )
        for x in fns
    ]
    return _Text(
        c,
        used,
        helpers,
        regions,
        states,
        unheld,
        storage,
        fields,
        readonly(mod, used, helpers, regions) if p.proof is not None else set(),
    )


def _header_of(p, mod, text, plan, state, *, named, extern, traps):
    """Emit the planned storage for a single initialization."""
    (k, state_bytes, writes), mem = state, copy.copy(mod.mem)
    mem.init = bytes(_held(p, state_bytes))
    mem.packs, extents, at = plan.layout(k)
    store = [] if named is None else named.header()
    store.extend(mod.result_decls())
    rows = copy.deepcopy(text.storage)
    store += storage_h(mem, plan.used, plan.helpers, plan.regions, at, rows, frozen=plan.frozen)
    if at is not None:
        objects = {key for key in mod.uses.objects if len(key) == 2 and key[0] in at}
        store += placed_h(at, objects)
    run = p.proof.states[k] if p.proof is not None and len(p.proof.states) > k else None
    written = mod.uses.writable
    store += objects_h(mem, mod.dobjs, mem.packs, extents, run, written, mod.ext_len, rows)
    store.extend(accessplan.definitions(mod.access_aliases))
    store += overrun_h(mod.dobjs, mod.ext_len, mod.ext_end)
    store += mod.state_h(text.fields, mem.init)
    store += block_objects_h(mem, mod, mem.packs, extents, k)
    store += rows_h(mem, mod)
    store += ([] if writes is None else io_h(writes)) + text.unheld
    for name, macro in (("CGEN_IX", IX), *lookaside.MACROS.items(), *semantic.MACROS.items()):
        store += macro.splitlines() if name in plan.used else []
    h = header_text(mem, plan.used, traps, mod.konsts, store + extern, set(plan.regions))
    return (h if named is None else named.value(h)), at, rows


def _blocks_info(mod):
    """What ``info`` says of the data blocks the ``.c`` uses, and of the objects in them."""
    mem = mod.mem
    objects_info = {
        b: {
            "objects": mod.block_objects(b)[0],
            "names": [f"O{b}_{j}" for j in range(len(mod.block_objects(b)[0]))],
            "direct": sum(j is not None for j in mod.block_objects(b)[1].values()),
            "searched": sum(j is None for j in mod.block_objects(b)[1].values()),
        }
        for b in sorted(mem.blocks_used)
        if mod.block_objects(b)[1]
    }
    blocks = {
        b: {
            "org": mem.blocks[b][0],
            "len": mem.blocks[b][1] - mem.blocks[b][0],
            "padding": [
                (mem.blocks[b][0] + int(lo), mem.blocks[b][0] + int(lo) + int(n) - 1)
                for lo, n in masks.runs(mem.padding(b))
            ],
        }
        for b in sorted(mem.blocks_used)
    }
    return {"blocks": blocks, "relocations": mod.relocations} | (
        {"block_objects": objects_info} if objects_info else {}
    )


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


def _smc_operands(state, cells, starts):
    """Count mutable operand bytes by promotion outcome, giving opcode starts priority."""
    counts = state.counts(_operands(cells, starts))
    del counts["mirrors"]
    counts["unlifted"] = sum(counts["bytes"].values())
    return counts


def _info(p, mod, cells):
    """What the lift and the printed module ``mod`` say of a translation of ``p`` whose
    self-modified instruction bytes are the mask ``cells``."""
    mem = mod.mem
    info = {
        "access_aliases": mod.access_aliases,
        "device_views": {
            n: v for n, v in mod.hw_names.items() if isinstance(v, deviceviews.DeviceView)
        },
        "state_moves": mod.transitions | {"accesses": mod.access_roles},
        "arrays": {name: a for a, (name, _, _) in mod.dobjs.items() if name in mod.arrays},
        "objects": {
            name: {"address": a, "state": name in mod.arrays}
            for a, (name, _, _) in mod.dobjs.items()
        },
        "rows": {
            name: dict(zip(("array", "offset"), row.nearest()), stride=row.stride)
            for name, row in mod.row_names.items()
        },
        "words": {low.removesuffix("_lo"): [low, high] for low, high in mod.words.items()},
        "idioms": {k: mod.idioms[k] for k in ("add", "sub", "shl", "shr", "store")},
        "regions": mem.regions,
        "code_span": mem.code_span,
        "code_held": mem.held,
        **_blocks_info(mod),
        "overruns": sorted(mod.extent_sites(), key=lambda o: o["pc"]),
        "unbounded": p.unbounded(),
        "unmirrored": sorted(mod.unmirrored),
        "reads": mod.reads(),
        "certified": None if p.proof is None else p.proof.summary(),
        "status": sorted(c.name for c in mod.entries if c.f.reads_status()),
        "unknown_access": mem.unknown,
        "jumps": p.jumps or {},
        "ptr_sets": {pc: sorted(w) for pc, w in sorted((p.ptr_sets or {}).items())},
        "structure": dict(mod.made),
        "provenance": {
            **mod.prov,
            "cells": [int(a) for a in np.flatnonzero(cells)],
            "classes": folds.records(
                p.classes,
                p.proof,
                None if p.proof is None else code_facts(p),
                p.synthetic,
                mod.prov.get("functions", {}),
            ),
        },
        "fixed": [] if p.fixed is None else p.fixed.tolist(),
        "state": {
            "cells": mod.state.counts(cells),
            "smc_operands": _smc_operands(mod.state, cells, p.starts),
            "span": mod.state.counts(mod.cells & ~cells),
            "vars": {mod.var_ref(a): a for a in sorted(mod.state.at)},
            "storage_policy": mod.storage_policy,
            "external_exclusions": {
                a: why for a, why in sorted(mod.external.items()) if a not in mod.state.at
            },
            "pointer_words": {
                a: b
                for a, b in sorted(mem.pairs.items())
                if (a in mod.state.at and b in mod.state.at)
                or (
                    a in mod.external
                    and b in mod.external
                    and mem.owner[a] >= 0
                    and mem.owner[a] == mem.owner[b]
                )
            },
            "opcodes": {
                a: {
                    "values": v,
                    "name": mod.var_ref(a),
                    "enum": list((mod.enum_of(a) or {}).values()),
                }
                for a, v in mod.opcodes.items()
            },
        },
    }
    if p.extents is not None:
        info["extents"] = mod.extents_info()
    return info


@dataclass
class _Prepared:
    mod: printer.Module
    states: dict
    stages: dict | None
    profile: mlirprofile.Profile | None
    cells: np.ndarray
    shared: set
    funcs: list
    traps: dict
    whys: dict


def _prepare(p, prefix, timed, placed, compact, storage, layout, observer):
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
    run = mlir.runner(build=True) if prefix is None else prefix
    if run is None:
        raise RuntimeError(f"needs {', '.join(mlir.TOOLS)} on PATH or Docker")
    optimized = mlir.optimize(text, run, emit.procedures(funcs))
    top = mlir.parse(optimized)
    capture = observer is not None and observer.boundary
    profile = mlirprofile.capture(optimized, top) if capture else None
    ids = mlirprofile.operation_ids(top) if observer else None
    del optimized
    timed("mlir")
    mod = _module(p, top, memory, symbols, regfile, placed=placed, compact=compact, layout=layout)
    mod.storage_policy = storage
    mod.access = access
    stages = {"mlir": observer.operations(mod, ids=ids)} if observer else None
    del ids
    mod.combine(run)
    if stages is not None:
        stages["llvm"] = observer.operations(mod)
    mod.prune()
    if p.init is None:
        states = {None: (0, p.image, None)}
    else:
        st = p.init[1]
        states = {
            a: (k, st.states[k], io_rows(st, k, p.sensitive)) for k, a in enumerate(st.labels)
        }
    return _Prepared(mod, states, stages, profile, memory[2], shared, funcs, traps, whys)


def _materialize(p, mod, states):
    return portable.materialize(
        mod,
        ((key, _held(p, image), rows) for key, (_, image, rows) in states.items()),
        prologue_name(p),
    )


def portable_modules(p, prefix=None):
    """Emit the initialized MLIR of each state directly, without constructing C syntax."""
    prepared = _prepare(p, prefix, lambda _: None, False, False, "isolated", None, None)
    return _materialize(p, prepared.mod, prepared.states)


def render(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
    p,
    header="cgen.h",
    prefix=None,
    lines=False,
    split=False,
    *,
    placed=False,
    compact=False,
    storage="isolated",
    layout=None,
):
    """``(c, h_text, info)`` of :class:`Program` ``p``: MLIR, structured and printed;
    ``compact`` retains byte offsets, separate table bases and byte arithmetic for 8-bit targets.
    ``lines``: with ``#line`` markers (*Translation cost*); ``split``: ``c`` the translation
    units ``{file: text}`` (:mod:`.units`), else one text; ``placed``: each data block at its
    address (:func:`placement`); ``layout``: what to call the data (:class:`.layout.Layout`)."""
    times, start = {}, time.perf_counter()

    def timed(part):
        """Give ``part`` the seconds since the last part."""
        nonlocal start
        now = time.perf_counter()
        times[part], start = times.get(part, 0) + now - start, now

    observer = inventory.observer.get()
    capture = observer is not None and observer.boundary
    prepared = _prepare(p, prefix, timed, placed, compact, storage, layout, observer)
    mod, states, stages = prepared.mod, prepared.states, prepared.stages
    if capture:
        modules = _materialize(p, mod, states)
    mod.partition()
    if stages is not None:
        stages["partition"] = observer.operations(mod)
    timed("layout")
    mod.frame = prepared.shared.intersection(mod.state.scalars).difference(mod.var_at)
    mod.plan_names()
    logical = portable_storage.plan(mod) if capture else {}
    mod.structure()
    if stages is not None:
        stages["plan"] = observer.operations(mod, planned=True)
    timed("structure")
    text = _text(p, mod, header)
    plan = representation.Plan.build(mod, text, placed)
    named = None if layout is None else Names(layout, mod, text.parts)
    c = text.parts if named is None else [named.part(x) for x in text.parts]
    entries = [name for _, name in p.entries] + ([] if prologue_name(p) is None else [p.init[0]])
    stem = header.rsplit(".", 1)[0]

    def unit_of(e):
        if e is units.STATE:
            return f"{stem}_state.c"
        return f"{stem}_{'shared' if e is None else e.removeprefix('cgen_')}.c"

    parts, extern = None, []
    if split:
        parts, head = units.split(c, entries, unit_of)
        extern = ["CGEN_EXTERN", *(cn.Printer(mod.marks.recs).visit(d) + ";" for d in head)]
    trap_pcs = [key[1] for key in prepared.traps]
    made = {
        a: _header_of(p, mod, text, plan, x, named=named, extern=extern, traps=trap_pcs)
        for a, x in states.items()
    }
    accesses = {}
    single = units.single(c)
    c_text, order = cn.render(single, mod.marks.recs, pieces=mod.pieces, accesses=accesses)
    trap_info = trapinfo.trap_info(
        prepared.funcs,
        prepared.traps,
        prepared.whys,
        mod.uses.traps,
        {"stores": p.stores or {}, "jumps": p.jumps or {}},
    )
    emission, line = cost.emission(mod, order, trap_info)
    line_map = {} if capture and lines else None

    def mapped(j):
        at = line(j)
        if line_map is not None:
            line_map[j] = at
        return at

    directive = mapped if lines else None
    files = None
    if parts is not None:
        files = {u: cn.render(xs, mod.marks.recs, directive)[0] for u, xs in sorted(parts.items())}
    elif lines:
        c_text = cn.render(single, mod.marks.recs, directive)[0]
    timed("print")
    headers = {a: cn.format_h(h) for a, (h, _, _) in made.items()}
    info = {
        "times": times,
        **_info(p, mod, prepared.cells),
        "traps": {k: key for key, k in prepared.traps.items() if k in mod.uses.traps},
        "trap_info": trap_info,
        "trap_kinds": trapinfo.count_kinds(trap_info),
        "runtime_traps": {OOB_TRAP: "unheld"} if text.helpers & OOB_HELPERS else {},
        "emission": emission,
        "headers": headers,
    }
    provenance = info["provenance"]
    provenance["functions"] = _files(provenance.get("functions", {}), c, entries, unit_of, split)
    if not split:
        provenance["constructs"] = constructs.access_records(
            c_text, accesses, None if p.proof is None else code_facts(p), p.proof, p.addr_sets
        )
    if placed:
        info["placed"] = {a: at for a, (_, at, _) in made.items()}
    if inventory.enabled.get():
        info["inventory"] = inventory.report(mod, text, made, info, p)
    if stages is not None:
        sample = None
        if capture:
            fixture = boundary.capture(
                parts if split else {None: single},
                {a: h for a, (h, _, _) in made.items()},
                mod.marks.recs,
                line_map,
            )
            sample = boundary.evidence(prepared.profile, plan, fixture, modules)
            sample["logical_storage"] = {str(k): v for k, v in logical.items()}
        observer.record(p, mod, stages, accesses, info, files if split else c_text, sample)
    if named is not None:
        info = named.info(info)
    return (files if split else c_text), next(iter(headers.values())), info


def _files(funcs, parts, entries, unit_of, split):
    """Provenance ``funcs`` (``{name: record}``), each with the ``file`` defining it: its
    unit when ``split``, else the one ``.c`` (None)."""
    reach = units.owners(parts, entries)
    out = {}
    for name, rec in funcs.items():
        who = reach.get(name, frozenset())
        unit = unit_of(next(iter(who))) if len(who) == 1 else unit_of(None)
        out[name] = {**rec, "file": unit if split else None}
    return out

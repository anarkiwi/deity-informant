# Overview

DI turns machine code for old CPUs into C99 that computes what the original
computed, and checks that it does by replaying both against a reference
interpreter. It has two lifting pipelines that share almost nothing, plus an
instruction-level toolkit for the NMOS 6510.

[The stack](../stack.md#layers) already tabulates each library's job and the
data crossing each boundary, and [its data flow](../stack.md#data-flow) gives
the certified NMOS flow in six steps. This document does not repeat those. It
names the pipelines and entry points that exist in the code, says which package
owns each stage, and shows the dependencies as imported.

## Pipelines

| Pipeline | Input | Output | CPUs | Optimized | Storage and names recovered |
|---|---|---|---|---|---|
| Native NMOS | 64 KiB image, entries, volatile ranges, optional certified facts | C99 per compile unit, a header per start state, `info` | NMOS 6502/6510 only | Rust IR passes, `mlir-opt`, LLVM `opt` through `di-state`, Python rewrites, EmitC rewrites | Yes |
| Flat backend | Any `deity_informant_ir.Provider`, a memory image, entries and stop PCs | One MLIR module with `di_run`, compiled by `deity-informant-emitc` | 6502, Z80, 6809, 68000, Z-machine | No | No: `ram[]`, `regs[]`, `port_read`, `port_write` |
| Instruction toolkit | Image bytes | Disassembly, P-Code text, SLEIGH module | NMOS 6510 | n/a | n/a |

The two lifting pipelines meet only at `deity_informant_emitc.emit`. The flat
backend never calls `llvm-irbridge` passes, the optimizer, or the standalone
lowering (`deity_informant/portable_replay.py:78`, `compiled`, hands
`Program.mlir()` straight to `emit`). A provider other than the NMOS one
therefore gets a correct but interpreter-shaped program: one C function with a
dispatch on PC.

### Native NMOS pipeline

```mermaid
flowchart TD
    subgraph evidence [deity-informant-evidence]
        E1[provenance, orbit, runfacts: certified facts]
        E2[synth: synthetic facts for the frontier]
    end
    subgraph analysis [deity-informant-analysis]
        A1[flow, ranges, frontier; Rust nmos::discovery]
    end
    subgraph memory [deity-informant-memory]
        M1[extents, records, layout]
    end
    subgraph di [deity-informant]
        D0[cgen.translate / cgen.lift]
        D1[program.lift: gather, underlay, join]
        D2[wholeprog.lift -> _native.lift_program<br/>crates/di-lift, crates/di-py]
        D3[memory_adapter.extents: layout, declared]
        D4[emit.emit: P-Code ops -> MLIR text]
        D5[mlir.optimize + optimizer.Module.combine/prune<br/>llvmopt via di-state]
        D6[portable.materialize: storage, windows, helpers, one module per state]
        D7[portable_units.compile_units: words, shifts, tails, names, devices]
        D9[rendering.render: info]
        D10[harness.replay vs reference]
    end
    subgraph bridge [llvm-irbridge]
        B1[Toolchain, Pipeline, MLIR reader]
    end
    subgraph emitc [deity-informant-emitc]
        C1[emit: verify, structure, name locals, print C99]
    end
    E1 --> D1
    E2 --> D1
    A1 --> D1
    D0 --> D1 --> D2
    D1 --> D3
    M1 --> D3
    D2 --> D4 --> D5 --> D6 --> D7 --> C1 --> D9 --> D10
    B1 -.-> D5
    B1 -.-> D6
    B1 -.-> C1
```

| Stage | Function | Consumes | Produces | Owner |
|---|---|---|---|---|
| Evidence | `cgen._lift` (`deity_informant/cgen/__init__.py:123`) | image, entries, `facts.Facts`, `synth` results | inputs to `program.lift` | evidence computes, DI passes through |
| Static lift | `program.lift` (`cgen/program.py:185`) | image, entries, volatile, facts | `program.Program` (about 45 fields) | DI |
| Native lift | `wholeprog.lift` (`wholeprog.py:172`) calling `_native.lift_program` | image, entry specs, `Runs`, `Host`, `Options` | functions as P-Code op tuples, guards, deopts, fold records | DI Rust crates over `deity-informant-6502` and `deity-informant-analysis` crates |
| Memory model | `memory_adapter.extents.layout`, `declared` (`memory_adapter/extents.py:324`, `:332`) | facts, images, entries, declarations | `deity_informant_memory` layout | memory decides, DI adapts |
| MLIR emission | `emit.emit` (`cgen/emit.py`) | `Program.funcs` | MLIR text over `func`, `cf`, `arith`, `memref`; `@M : memref<65536xi8>` | DI |
| Optimization | `mlir.optimize` (`cgen/mlir.py:63`), `Module.combine` (`cgen/optimizer.py:177`), `Module.prune` (`:504`) | MLIR text, facts on the `Module` | optimized generic-form MLIR held as `func.Func` objects | DI schedules; `llvm-irbridge` runs tools |
| Standalone lowering | `portable.materialize` (`cgen/portable.py:705`) | `Module`, start states, optional `layout.Layout` | one executable MLIR module per start state; `Storage` objects | DI |
| Compile units | `portable_units.compile_units` (`cgen/portable_units.py:166`) | per-state modules | C source per unit, header per state, emitc `Semantics` | DI; emitc prints |
| C emission | `deity_informant_emitc.emit` | MLIR text, `Options`, `Semantics` | `Result(source, header, source_map, diagnostics, pieces)` | emitc |
| Report | `rendering.render` (`cgen/rendering.py:308`) | everything above | `info` dict, about 35 keys | DI |
| Validation | `harness.replay` (`cgen/harness.py:163`) | C, image, calls | equality of bus writes and RAM with the reference | DI |

### Flat backend

```mermaid
flowchart LR
    P[Provider.effects<br/>deity-informant-ir contract] --> R[ir.reference.decode: Block per PC and bytes]
    R --> G[portable.Program.discover / graph]
    G --> X[Program.run: Python interpretation]
    G --> M[portable_mlir.emit: guarded MLIR, di_run]
    M --> C[deity_informant_emitc.emit]
    C --> Y[portable_replay.compiled: C via shared.py]
```

Every box but `Provider.effects`, `reference.decode` and `emit` is DI
(`deity_informant/portable.py`, `portable_mlir.py`, `portable_replay.py`,
`shared.py`). See [flat-backend.md](flat-backend.md).

## Entry points

| Entry | Where | Pipeline |
|---|---|---|
| `deity-informant disasm`, `pcode`, `emit-sleigh` | `deity_informant/cli.py` | Instruction toolkit |
| `python -m deity_informant.cgen IMAGE --org … --entry PC:NAME …` | `cgen/__main__.py` | Native NMOS; `--standalone` selects `translate_portable` |
| `cgen.translate(...)` | `cgen/__init__.py:65` | Native NMOS, with replay harness inputs |
| `cgen.translate_portable(...)` | `cgen/__init__.py:150` | Native NMOS, standalone API |
| `cgen.lift`, `cgen.render`, `cgen.render_portable`, `rendering.portable_modules` | `cgen/program.py:185`, `cgen/rendering.py:308`, `:433`, `:266` | Native NMOS, by stage |
| `wholeprog.lift`, `lift_many`, `check`, `reference_call`, `reference_calls` | `wholeprog.py:172`–`:304` | Native lift only |
| `portable.Program(provider)`: `.discover`, `.graph`, `.run`, `.mlir` | `portable.py:64` | Flat backend |
| `portable.Batch`, `portable_replay.compiled` | `portable.py:193`, `portable_replay.py:78` | Flat backend evidence and C replay |
| `python -m deity_informant.cgen.planner` | `cgen/planner.py:57` | Inspect the MLIR handed to emitc |
| `cgen.harness.translate_and_replay` | `cgen/harness.py:270` | Native NMOS validation |
| `smc.quality`, `smc.scorecard` | `smc/quality.py`, `smc/scorecard.py` | Quality scoring of a native lift |
| `tools/*.py` | [cli-tools.md](cli-tools.md) | Both |

## Packages

Sibling repositories were read at these `origin/main` commits.

| Package | Version | Commit | Python lines |
|---|---|---|---|
| llvm-irbridge | 0.3.2 | `01371d0` | 1,263 |
| deity-informant-ir | 0.1.5 | `dbcead4` | 1,572 |
| deity-informant-6502 | 0.2.5 | `d224704` | 2,606 |
| deity-informant-z80 | 0.2.4 | `b89c052` | 1,015 |
| deity-informant-6809 | 0.1.4 | `48379ea` | 481 |
| deity-informant-68000 | 0.1.4 | `fa7a071` | 959 |
| deity-informant-zcode | 0.4.0 | `f273bc4` | 3,456 |
| deity-informant-analysis | 0.2.3 | `d790e5d` | 5,955 |
| deity-informant-memory | 0.1.2 | `b22bfe7` | 2,625 |
| deity-informant-evidence | 0.1.1 | `d02c725` | 9,867 |
| deity-informant-emitc | 0.3.1 | `f934d9b` | 4,082 |
| deity-informant | 0.119.1 | `ca9e8873` | 22,805 (+12,618 Rust) |
| deity-informant-zil | 0.6.0 | `9ac503b` | 7,419 |
| sidlifter | 0.4.0 | `ec8e374` | 48,647 |

### Dependencies as imported

Solid edges are imports found in source and declared in `pyproject.toml`.
Dashed edges are Rust crate dependencies pinned by git tag in `Cargo.toml`.

```mermaid
flowchart BT
    ir[deity-informant-ir]
    p6502[deity-informant-6502]
    pother[z80 / 6809 / 68000 / zcode]
    analysis[deity-informant-analysis]
    evidence[deity-informant-evidence]
    memory[deity-informant-memory]
    bridge[llvm-irbridge]
    emitc[deity-informant-emitc]
    di[deity-informant]
    zil[deity-informant-zil]
    sid[sidlifter]
    rcm[retrochipmap]
    jen[jennings]

    p6502 --> ir
    pother --> ir
    analysis -->|nmos extra| p6502
    evidence --> ir
    evidence -->|cpu extra| p6502
    evidence -->|cpu extra| analysis
    evidence -->|cpu extra| jen
    memory --> ir
    emitc --> bridge
    di --> ir
    di --> p6502
    di --> analysis
    di --> evidence
    di --> memory
    di --> emitc
    di --> bridge
    di --> rcm
    di --> jen
    zil --> ir
    zil --> pother
    zil --> bridge
    sid --> di
    sid --> p6502
    sid --> analysis
    sid --> evidence
    sid --> memory
    sid --> emitc
    sid --> bridge
    p6502 -.->|crate ir v0.1.0| ir
    analysis -.->|crate ir v0.1.0, 6502 v0.2.1| p6502
    di -.->|crates 6502 v0.2.1, analysis v0.2.1, ir v0.1.0| analysis
```

What this graph shows that [the distribution table](../architecture.md#distribution-boundaries)
does not:

- `deity-informant-analysis` imports `deity_informant_6502` from Python under
  its `nmos` extra and depends on the 6502 crate under its `nmos` feature. The
  table says it depends on IR only and "must not know a CPU".
- `deity-informant-analysis` does not import `deity_informant_ir` from Python
  at all. Its IR dependency is Rust only.
- `deity-informant-evidence` with its `cpu` extra imports the 6502 provider,
  analysis and jennings. DI requires that extra, so the table's "IR" is the
  bare-install answer and not what DI links against.
- DI does not import any of `z80`, `6809`, `68000` or `zcode` from the package;
  only `tools/` and tests do, through `docker/provider-requirements.txt`.
- DI depends directly on `retrochipmap`, `retrochipformat`, `jennings` and
  `gateburner`, none of which are rows of the table.

### DI's imports of its family

From `python tools/importgraph.py deity_informant --external`:

| Imported package | Import statements | Importing DI modules | Where |
|---|---|---|---|
| `deity_informant_6502` | 130 | 33 | `cgen/` (10 modules), `smc/` (13), `memory_adapter/`, `sleigh/`, `cli`, `wholeprog`, `underlay`, `records`, `call_layout`, `hello_world` |
| `deity_informant_analysis` | 33 | 19 | `cgen/` (13 modules), `memory_adapter/`, `smc/`, `sleigh/smc.py`, `underlay` |
| `llvm_irbridge` | 20 | 8 | `cgen/` only, enforced by `tests/test_boundaries.py` |
| `deity_informant_evidence` | 15 | 9 | `cgen/__init__`, `cgen/__main__`, `cgen/program`, `memory_adapter/extents`, `smc/`, `underlay`, `wholeprog` |
| `deity_informant_memory` | 12 | 2 | `cgen/program.py`, `memory_adapter/extents.py` |
| `deity_informant_emitc` | 7 | 5 | `cgen/__init__`, `cgen/planner`, `cgen/portable_inventory`, `cgen/portable_units`, `portable_replay` |
| `deity_informant_ir` | 3 | 2 | `portable.py`, `memory_adapter/extents.py` |

The IR contract package is the least-used dependency of the native pipeline:
the NMOS path reaches instruction semantics through `deity_informant_6502`
directly and through the Rust crates, not through `ir.Provider`. The IR
contract seam is real only for the flat backend.

### DI's internal shape

From `python tools/importgraph.py deity_informant --group 2`:

| Group | Modules | Lines | Fan-in | Fan-out |
|---|---|---|---|---|
| `cgen` | 56 | 14,607 | 2 | 7 |
| `smc` | 25 | 4,914 | 0 | 5 |
| `memory_adapter` | 4 | 609 | 1 | 0 |
| `portable_mlir` | 1 | 442 | 2 | 1 |
| `wholeprog` | 1 | 328 | 2 | 3 |
| `underlay` | 1 | 304 | 1 | 0 |
| `portable` | 1 | 271 | 2 | 1 |

There are no import cycles, at import or through deferred imports. Within
`cgen`, 24 modules named `portable*` hold 5,794 lines. The module tables are in
[review.md](review.md#module-size-and-cohesion).

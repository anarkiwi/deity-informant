# Design

These documents describe deity-informant (DI) as the code stands, review that
design, and propose one outstanding feature. They complement the reference
documents one level up: those say how to use a piece, these say what each piece
owns, what it assumes, and where the design is weak.

All numbers and `path:line` citations were taken at DI commit `ca9e8873`
(0.119.1). Sibling repositories were read at the commits listed in
[the overview](overview.md#packages). Nothing here was measured by running a
lift; every claim is from reading source, and a claim that is inferred rather
than read is marked *inferred*.

| Document | Covers |
|---|---|
| [overview.md](overview.md) | What DI is for, the pipelines that exist, each entry point, the data between stages, the owning package of each stage, and the dependency graph as imported |
| [lifting.md](lifting.md) | Native NMOS whole-program lifting, the `Program` record, and the IR contract seam to providers |
| [flat-backend.md](flat-backend.md) | The provider-generic flat backend: `portable.py`, `portable_mlir.py`, `portable_replay.py` |
| [mlir-optimization.md](mlir-optimization.md) | MLIR emission, the LLVM and MLIR toolchain, the optimizer `Module`, and every pass schedule |
| [standalone-lowering.md](standalone-lowering.md) | `cgen/portable*.py`: storage, layout, records, tables, words, devices, names, compile units |
| [verification.md](verification.md) | Reference interpreters, replay harnesses, traps, quality metrics and the scorecard |
| [smc.md](smc.md) | The `smc/` package: SMC scenario space and the unrelated quality code that shares it |
| [adapters.md](adapters.md) | `memory_adapter/`, `underlay.py`, `devices.py` and the evidence inputs |
| [cli-tools.md](cli-tools.md) | The console script, `python -m deity_informant.cgen`, and `tools/` |
| [layout.md](layout.md) | Where program bytes end up in the C, every mechanism that moves, copies, mirrors or splits them, and the requirements for a layout round-trip check |
| [review.md](review.md) | Critical review: findings ranked by consequence, each with evidence and a remedy, and a roadmap |
| [naming.md](naming.md) | Proposal: caller-decided names. Every place a name is data today, and the migration |
| [wide-arithmetic.md](wide-arithmetic.md) | Multi-byte arithmetic: current state, what a sound treatment needs, interactions |

## Terms used here

"Portable" names three unrelated things in the tree. These documents use one
term for each.

| Term here | Code | Meaning |
|---|---|---|
| flat backend | `deity_informant/portable.py`, `portable_mlir.py`, `portable_replay.py` | Any `deity_informant_ir.Provider` lowered to a guarded interpreter-shaped MLIR module |
| standalone lowering | `deity_informant/cgen/portable*.py` | The NMOS native lift turned into executable standard MLIR with initialized storage, for `deity-informant-emitc` |
| standalone API | `cgen.translate_portable`, `rendering.render_portable`, `rendering.portable_modules` | Entry points that return the standalone lowering without the replay harness |

## Measuring the structure

`tools/importgraph.py` derives the module tables and dependency diagrams in
these documents. It parses source with `ast`, so it needs nothing installed but
`networkx` and `tqdm`.

```sh
python tools/importgraph.py deity_informant                    # module, lines, fan-in, fan-out; then cycles
python tools/importgraph.py deity_informant --group 2          # the same by subpackage
python tools/importgraph.py deity_informant --group 2 --mermaid
python tools/importgraph.py deity_informant --external         # imports from outside the roots, with importing-module counts
```

An edge `a -> b` exists where the source of `a` imports `b` at any depth,
including inside a function. A cycle is reported as "at import" when every edge
of it is a module-level import, else "through deferred imports". Fan-in and
fan-out count distinct modules within the given roots.

`tools/doclinks.py` checks `docs/*.md` and `README.md` only
(`tools/doclinks.py`, `files()`). The links in this directory were checked by
calling its `check()` on these files directly.

# Command line and tools

DI has one console script, a few module entry points, and 35 scripts under
`tools/` plus four in `tools/lab/`. The scripts are not installed; `[tool.importlinter]` forbids the
package from importing them ([testing.md](../testing.md#boundaries-and-dependencies)).

## Installed entry points

| Command | Module | Does | Pipeline |
|---|---|---|---|
| `deity-informant disasm FILE --org N [--start] [--count]` | `cli.py` | Linear disassembly with illegal opcodes | Instruction toolkit |
| `deity-informant pcode FILE --org N --at PC` | `cli.py` | P-Code of one instruction | Instruction toolkit |
| `deity-informant emit-sleigh [-o DIR] [--magic]` | `cli.py`, `sleigh/` | Build the 6510 SLEIGH module with the SMC overlay | Instruction toolkit |
| `python -m deity_informant.cgen IMAGE --org N --entry PC:NAME … -o OUT.c` | `cgen/__main__.py` | Translate and write C, header, info | Native NMOS |
| `python -m deity_informant.cgen.planner` | `cgen/planner.py:57` | Report on the MLIR handed to emitc | Native NMOS |
| `python -m deity_informant.smc.scorecard`, `…smc.corpus` | `smc/scorecard.py:315`, `smc/corpus.py:162` | Scorecard and regression corpus | Quality |

The console script covers only the instruction toolkit. The product most users
come for, lifting to C, has no console script: it is `python -m
deity_informant.cgen`. [lifter.md](../lifter.md#command-line) documents the
first three and [cgen.md](../cgen.md#translation) the fourth.

`cgen/__main__.py` is also a library: `tools/cgenplay.py` imports it and
sidlifter imports `addr_range` from it.

## Tools by purpose

### Lifting front ends

| Tool | Pipeline | Does |
|---|---|---|
| `wplift.py` | Native lift | Lift an image and `wholeprog.check` it |
| `cgenplay.py` | Native NMOS | Translate, compile, replay against the reference, print metrics |
| `flat_lift.py` | Flat backend | Shared driver: record a reference emulator's calls, lift one flat program, replay in C |
| `ay_lift.py`, `vectrex_lift.py`, `sndh_lift.py`, `zcode_lift.py` | Flat backend | Z80 AY music, 6809 Vectrex cartridges, 68000 SNDH music, Z-machine stories |
| `portable_corpus.py` | Flat backend | Reference, checked IR replay and compiled C across the Z80 corpus |

### Printers that predate the C generator

| Tool | Does |
|---|---|
| `pcode2c.py` | A pickled `Program.functions` as C with gotos |
| `pcode2mlir.py` | The same as MLIR, through `cgen.emit` |
| `structure.py` | `mlir-opt --lift-cf-to-scf` and upstream EmitC: structured C |
| `cplay.py`, `cslice.py` | Replay and Frama-C slice of that C |

[structured.md](../structured.md) documents these. They are a third path from
lifted P-Code to C, independent of both `deity-informant-emitc` and the
standalone lowering, kept for the Frama-C slice test in CI.

### Measurement of generated C

| Tool | Does |
|---|---|
| `ctree.py` | tree-sitter parse of C for the tools below |
| `cmetrics.py` | Lines, statements, branches, gotos, loops |
| `cclones.py` | Repeated code up to names and constants |
| `csize.py` | Code size attribution of a 6502-compiled translation |
| `folds.py` | Fold attribution from `info.json` ([folds.md](../folds.md)) |

`smc/structure.py` in the package and `tools/ctree.py`/`cmetrics.py` both
parse generated C with tree-sitter and count control flow; they share no code.

### Regression and identity

| Tool | Does |
|---|---|
| `cgenref.py`, `liftref.py` | Keep generated C, and native lifts, as references and diff them ([testing.md](../testing.md#generated-output-identity)) |
| `analysis_snapshot.py`, `analysis_cases.py`, `compare_ranges.py` | Capture and compare analysis stages across builds |
| `smcgen.py` | Regenerate the SMC witness corpus and expectation tables |
| `progsrs.py` | Rust fixtures from `tests/wholeprog_progs.py` |
| `fuzzsweep.py`, `mutsweep.py` | Guard-fuzz seeds in parallel; source mutation testing |

### Repository checks

| Tool | Does | In CI |
|---|---|---|
| `doclinks.py` | Resolve every internal link of `docs/*.md` and `README.md` | Through `tests/test_doclinks.py` |
| `bare_imports.py`, `check_install.py` | Import every module in a bare install; smoke-test a wheel or sdist | Yes |
| `manifests.py` | Family packages unpinned, one version, Dependabot entries | Yes |
| `testimages.py` | Provision Docker images before tests | Local |
| `heapwatch.py`, `profsum.py` | Per-test heap growth; py-spy profile summary | Local |
| `importgraph.py` | Module sizes, fan-in, fan-out, cycles, outside imports ([usage](README.md#measuring-the-structure)) | No |

### Pass-schedule experiments

`tools/lab/` (`dataset.py`, `experiment.py`, `schedule.py`, `study.py`) records
the compiler calls of a lift and compares MLIR schedules offline with
stoneburner ([mlir-experiments.md](../mlir-experiments.md)).

## Known limits

- CI runs `black --check` on `tools/` and `pylint` on `deity_informant/` only
  (`.github/workflows/ci.yml:91`, `:93`). Tools are not linted, and are outside
  the coverage source.
- `doclinks.py` globs one directory level, so documents in a subdirectory of
  `docs/` are not checked.
- Six tools import another tool as a module (`ctree`, `pcode2c`, `flat_lift`,
  `cgenref`, `cmetrics`, `analysis_cases`), so they run only with `tools/` on
  the path.

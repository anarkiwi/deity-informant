# Command line and tools

DI has one console script, module entry points and development scripts in
`tools/` and `tools/lab/`. The scripts stay in the checkout. `[tool.importlinter]` forbids the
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

### Serialized lifts

| Tool | Does |
|---|---|
| `pcode2mlir.py` | A pickled `Program.functions` as MLIR or as C99 through `deity-informant-emitc` |
| `cplay.py`, `cslice.py` | Replay and Frama-C slice of that C |

See [structured.md](../structured.md) for the host interface and replay checks.

### Measurement of generated C

| Tool | Does |
|---|---|
| `cmetrics.py` | Lines, statements, branches, gotos, loops |
| `cclones.py` | Repeated code up to names and constants |
| `csize.py` | Code size attribution of a 6502-compiled translation |
| `folds.py` | Fold attribution from `info.json` ([folds.md](../folds.md)) |

The tools and SMC scorecard share the tree-sitter C parser and control-flow
counts in `deity_informant/ctree.py`.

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
| `doclinks.py` | Resolve every internal link of `docs/**/*.md` and `README.md` | Through `tests/test_doclinks.py` |
| `bare_imports.py`, `check_install.py` | Import every module in a bare install; smoke-test a wheel or sdist | Yes |
| `manifests.py` | Family packages unpinned, one version, Dependabot entries | Yes |
| `testimages.py` | Provision Docker images before tests | Local |
| `heapwatch.py`, `profsum.py` | Per-test heap growth; py-spy profile summary | Local |
| `importgraph.py` | Module sizes, fan-in, fan-out, cycles, outside imports ([usage](README.md#measuring-the-structure)) | No |

### Pass-schedule experiments

`tools/lab/` (`dataset.py`, `experiment.py`, `schedule.py`, `study.py`) records
the compiler calls of a lift and compares MLIR schedules offline with
stoneburner ([mlir-experiments.md](../mlir-experiments.md)).

## Running the tools

Run scripts with `python tools/<script>.py` so Python can find sibling
modules such as `flat_lift` and `pcode2mlir`. CI checks the package and
tools with Black and pylint.

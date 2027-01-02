# The `smc` package

`deity_informant/smc/` is 25 modules and 4,914 lines. Its `__init__` docstring
says "Progressive generation and completeness verification of 6502/6510 SMC
scenarios". That describes about half of it. The other half is the lift-quality
scorecard, which has nothing to do with self-modifying code and is documented
in [verification.md](verification.md#quality).

[smc-scenarios.md](../smc-scenarios.md) documents the scenario framework and
[lift-quality.md](../lift-quality.md) the scorecard. This document says which
module belongs to which, what each half depends on, and what ties them.

## Two subsystems in one package

| Subsystem | Modules | Lines |
|---|---|---|
| SMC scenarios | `space` (270), `machines` (174), `feasible` (93), `classify` (132), `oracle` (114), `banked` (407), `gadgets` (266), `generate` (325), `witnesses` (156), `expect` (68), `outcomes` (83), `asm` (33) | 2,121 |
| Quality scorecard | `structure` (858), `scorecard` (369), `metrics` (232), `corpus` (221), `semantics` (180), `audit` (175), `quality` (105), `exercise` (118), `selection` (70) | 2,328 |
| Synthetic programs for the scorecard | `storage_cases` (236), `variations` (128), `playroutine` (100) | 464 |

`pyproject.toml` already draws this line for dependency checking:
`[tool.boundaries.extras]` lists `smc.corpus`, `exercise`, `metrics`,
`quality`, `scorecard`, `structure` under the `quality` extra, because they
need tree-sitter and pyelftools.

The only import from the scenario half into the quality half is `asm`
(`smc/asm.py`, a 33-line wrapper over `jennings.dasm`), which both use to
assemble test programs.

## SMC scenarios

### Responsibility

Enumerate every way a 6502 program can write a byte that is later fetched as
code, decide which combinations a given machine permits, synthesize a witness
program for each, label it with an oracle, and record whether the lift handles
it.

### Data flow

| Stage | Module | Input | Output |
|---|---|---|---|
| Feature space | `space.cells` | P-Code templates of all 256 opcodes (`deity_informant_6502.isa.OPCODES`), a `Machine` | `Cell` tuples: writer channel, target role, timing, mapping |
| Machine | `machines` | — | `FLAT`, `BANKED`: roles as address ranges, writers, mappings |
| Feasibility | `feasible` | `Cell`, `Machine` | feasible, or refuted with the violated rule |
| Witness | `gadgets`, `generate`, `witnesses` | feasible cell | assembled program |
| Oracle | `oracle` (jennings native core), `banked` (P-Code MPU over a bank map) | program | observed writes and fetches |
| Classification | `classify` | oracle run | the cells a run actually exhibits |
| Outcome | `outcomes`, `expect` | witness, `wholeprog.lift` | lift outcome or gap per cell |

### Key property

The space is derived, not listed: `space.py` reads each opcode template's
address data flow to find the store channels (`CHANNELS`, `space.py:29`), so a
new opcode form or machine role changes the space mechanically. Completeness is
then checkable: every feasible cell has a witness whose oracle classification
is that cell ([smc-scenarios.md](../smc-scenarios.md#completeness-checks-tests)).
This is the part of DI that most nearly meets the owner's standard of analysis
over pattern lists.

### Limits

- NMOS only by construction: it reads `deity_informant_6502` templates.
- `machines.py` describes two synthetic machines. A real machine's banking
  comes from `retrochipmap` elsewhere in DI, not from here.

## Quality scorecard

See [verification.md](verification.md#quality) for what it measures. Placement
facts:

- `structure.py` is the largest module of the package and the fourth largest
  of DI. It imports nothing from DI (fan-out 0); it is a C metrics library
  that happens to live here.
- `quality.py`, `scorecard.py`, `exercise.py`, `corpus.py` import `cgen`
  (`cgen.cost`, `cgen.infojson`, `cgen.harness`) and `batch`.
- `playroutine.py`, `variations.py` and `storage_cases.py` generate synthetic
  init/play programs. They write SID registers by address: `STA $D400` and
  offsets from it (`smc/playroutine.py:56`, `smc/storage_cases.py:53`,
  `smc/variations.py:31`).
- `selection.py:58` reduces a witness by deleting lines that start with
  `STA $D4`: the reducer knows the synthetic grammar's output device by the
  text of its address.

These are test-corpus generators for one machine's sound chip, inside the
installed package, under a name about self-modifying code.

## Who uses the package

| Consumer | Imports |
|---|---|
| `tools/smcgen.py` | `smc.expect`, `machines`, `outcomes`, `space` |
| `tools/cgenplay.py` | `smc.metrics` |
| `tools/lab/*.py` | `smc.exercise`, `playroutine`, `selection` |
| `tools/analysis_cases.py`, `tools/compare_ranges.py` | `smc.asm` |
| sidlifter | `smc.asm.assemble` (4 modules), `smc.oracle`, `smc.classify`, `smc.machines`, `smc.space`, `smc.expect`, `smc.outcomes`, `smc.exercise`, `smc.scorecard` |

sidlifter imports `smc.asm.assemble` from four modules as a general-purpose
assembler entry. An assembler wrapper is not an SMC concept; its placement
makes a consumer depend on this package for something unrelated.

## Extension points

- A new `Machine` in `machines.MACHINES`.
- New synthetic program features in `playroutine.cases`.
- New counters; see [verification.md](verification.md#extension-points).

## Known limits

- The package name and docstring describe half its content.
- `smc.scorecard` has fan-in 0 within DI: it is an entry point
  (`main(argv)`), not a library, and is not registered as a console script.

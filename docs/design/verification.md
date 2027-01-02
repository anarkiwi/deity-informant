# Verification, references and quality metrics

DI establishes two different things and the code for them is interleaved:

- **Correctness**: the lift and the C compute what the machine computes. This
  is decided by replay against a reference interpreter and is pass or fail.
- **Quality**: how readable and how small the C is. This is measured by
  counters and is a matter of degree.

Use is documented in [testing.md](../testing.md),
[lift-quality.md](../lift-quality.md),
[quality-structure.md](../quality-structure.md) and
[quality-semantics.md](../quality-semantics.md). This document covers what each
mechanism proves and what it only counts.

## Responsibility

| Unit | Kind | Owns |
|---|---|---|
| `_native.reference_call`, `reference_calls` (`wholeprog.py:277`, `:284`) | Correctness | The reference interpreter: run one call to its `RTS` on the native NMOS core, log bus accesses |
| `wholeprog.check` (`wholeprog.py:304`) | Correctness | Lifted P-Code against the reference: log, registers, PC, halt, cycles when counted, and all of memory except unused stack |
| `cgen/harness.py` (321), `cgen/harness.c` | Correctness | Compile the C, replay calls, compare the log of volatile accesses with the reference. RAM is not compared; see [layout.md](layout.md#why-output-equality-does-not-enforce-it) |
| `deity_informant_ir.reference` | Correctness | The provider-neutral reference for the flat backend |
| `portable_replay.compiled`, `tools/flat_lift.py` | Correctness | Flat backend C against the provider's Python execution and an independent emulator |
| `cgen/traps.py` (147), `cgen/marks.py` (69), `cgen/cost.py` (103), `cgen/portable_cost.py` (117) | Report | What each trap stands for; which C lines belong to which instruction; emission counts |
| `cgen/folds.py` (288) | Report | Why copies were or were not folded |
| `smc/audit.py` (175) | Correctness and coverage | Isolated replay with GCC coverage and UBSan |
| `smc/structure.py` (858) | Quality | Counters over the C text, parsed with tree-sitter |
| `smc/semantics.py` (180), `smc/metrics.py` (232) | Quality | Counters over `info["inventory"]`; object size; play time |
| `smc/quality.py` (105), `smc/scorecard.py` (369) | Quality | One scorecard row per lift; rates; aggregation |
| `tools/cgenref.py`, `tools/liftref.py` | Regression | Generated output kept as a reference and diffed ([testing.md](../testing.md#generated-output-identity)) |

## Correctness

### What replay compares

`harness.replay` (`cgen/harness.py:163`) makes each call on the compiled C and
on the reference from the same image, and asserts equality of:

- the ordered log of volatile accesses, `(address, value, write)`, restricted
  on reads to those the caller declared sensitive (`_wanted`, `:151`);
- the trap result: the C must not trap unless the caller expects call `n` to
  trap with kind `k`.

`wholeprog.check` compares more, at the P-Code level: registers, PC, halt
reason and every byte of RAM except the unused stack (`wholeprog.py:318`–
`:324`).

### What replay proves

Equality on the calls made. It is a test, not a proof: coverage is whatever the
calls reach. The design compensates in two ways.

1. **Deopts**. Every assumption of the lift is guarded, and a guard that fails
   calls `trap(k)`. So on an input the evidence did not cover, the C stops
   rather than computing something else. `info["trap_info"]` says what each
   trap stands for.
2. **Certified facts**. With a proof, the facts are exact over play's whole
   orbit ([certified.md](../certified.md)), so "the calls made" is every state
   play can reach from the given start states, and a trap is then provably
   unreachable for those starts (`proven_traps` in `smc/quality.py:74`).

The soundness of the whole therefore reduces to: guards are placed wherever an
assumption is used, and the reference is right. The first is the native lift's
responsibility. The second is checked independently of DI: each provider is held to the IR
contract by `deity_informant_ir.testing.conform`, and the provider repositories
test their semantics against independent emulators. *Inferred* from the
provider extras (`reference`) and `py65` in DI's `dev` extra; I did not audit
those suites.

### The state-independence check

`compile_units` refuses output whose code differs between start states
(`cgen/portable_units.py:232`). This is the one structural invariant the
lowering checks on its own output.

## Quality

### The scorecard

`smc.quality.measure` (`smc/quality.py:36`) produces one flat dict per lift by
merging:

| Source | Function | Reads |
|---|---|---|
| Replay with coverage | `audit.replay` | Compiled C under `gcov` and UBSan |
| Trap and guard counts | inline | `info["trap_info"]`, `info["trap_kinds"]` |
| Emission artifacts | `cost.sites` | `info["emission"]` |
| Word idioms | inline | `info["idioms"]` |
| Visit-weighted recovery | `weighted` | `info["inventory"]["semantic"]` |
| I/O roles | `io_roles` | inventory rows and `deity_informant_6502.isa.bus_roles` |
| Semantic counters | `semantics.analyze` | inventory |
| Structural counters | `structure.analyze` | **the C text** |
| Timing and memory | inline | `info["times"]`, `gateburner` |

`smc/scorecard.py:18`–`:60` then turns pairs of counters into rates
(`_RATES`, higher is better) and costs (`_COSTS`, lower is better).

### Structural counters read names

`smc/structure.py` parses the C with tree-sitter and walks the tree. Most of
its 96 counters are structural (`gotos`, `cyclomatic`, `max_nesting`) and
sound as counts. A subset scores naming, and decides by the spelling of
identifiers:

| Counter | Decided by | `smc/structure.py` |
|---|---|---|
| `anonymous_locals`, `anonymous_parameters` | Name is an ordinal stem plus digits (`arg`, `v`, `tmp`, …), after stripping `mlir_load_` or `mlir_` | `:19`–`:54` |
| `register_locals` | Name matches `reg_{a,x,y}_…` | `:57`–`:66` |
| `generic_array_accesses`, `anonymous_state_views` | Name is `data`, `state`, `table`, `io_data` plus four hex digits | `:25`, `:35` |
| `named_loads` | Name starts with `mlir_load_` | `:334` |
| `word_join_calls`, `word_joins` | Callee is `word_join` or starts with `word_join_` | `:503` |
| `io_data_accesses` | Name starts with `io_data_` | `:520` |
| `c_address_only_globals` | Name starts with `global_` | `:797` |
| `ordered_word_write_calls` | Name matches `write_…_hi_lo` or `_lo_hi` | `:77` |
| State member access | Text starts with `mlir_state.` | `:819` |
| `trap_calls` | Callee is `trap` | `:131` |

These patterns are the generator's current spellings, restated. The generator
and the metric are coupled through strings: renaming `data_` to anything else
in `portable.py:120` changes `generic_array_fraction` without changing the
program. A metric that can be moved by a rename measures the rename.
[naming.md](naming.md#metrics) proposes reading `info["names"]` instead.

### Counters over C text elsewhere

`portable_cost.structure` (`cgen/portable_cost.py:9`–`:18`) counts functions
as lines ending `) {` that start with an identifier character, and gotos as
lines starting `goto `. It does not parse. `tools/cmetrics.py` and
`tools/ctree.py` do parse, with tree-sitter.

## Inputs and outputs

| Function | Input | Output |
|---|---|---|
| `harness.translate_and_replay` (`cgen/harness.py:270`) | image, entries, volatile, calls, options | `Replayed` (C, header, info, call count, seconds) or `AssertionError` |
| `wholeprog.check` | image, native `Program`, `[(pc, a)]`, volatile | `None` or the first mismatch tuple |
| `smc.quality.measure` | `Replayed`, image, entries, calls, volatile, proof | `dict[str, number]` |
| `structure.analyze(source, storage=, fetches=)` (`smc/structure.py:801`) | C text, optional inventory storage map | `dict[str, int]` with `c_` prefixes |

## Invariants

- The harness starts every entry from the provider's `INITIAL` register file
  with `A` set and the status byte `ENTRY_P = 0` (`cgen/harness.py:61`–`:68`).
- `quality.measure` accepts only `init` followed by `play(0)` calls
  (`smc/quality.py:38`–`:44`): the scorecard is specific to the init/play
  shape of a music routine.

## Extension points

- `observe` on `harness.replay` and on `portable.Program.run`.
- `trap=(n, k)` to assert an expected deopt.
- New counters are added to the `_COUNTERS` string (`smc/structure.py:84`) and,
  for a rate, to `_RATES` or `_COSTS`.

## Known limits

- Correctness is by test on the NMOS path unless a proof is supplied; there is
  no static check that a guard exists for each assumption.
- Quality code lives in `smc/`, whose docstring is about SMC scenarios; see
  [smc.md](smc.md).
- The scorecard's naming metrics are spelling tests (above), and
  `quality.measure` depends on `gateburner` for a memory high-water mark
  (`smc/quality.py:47`).
- Tests assert on generated spelling too: 165 lines under `tests/` have the
  form `assert "<literal>" in …` or `not in`; see
  [review.md](review.md#f8-tests-assert-spelling).

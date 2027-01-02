# Comparing MLIR pass schedules

Install the development dependencies and the C lift toolchain. The lift runs every
LLVM and MLIR tool through one [llvm-irbridge](https://github.com/anarkiwi/llvm-irbridge)
toolchain and names passes as its pipelines. The experiments record, rerun and
substitute those calls with llvm-irbridge.
[stoneburner-mlir](https://github.com/anarkiwi/stoneburner-mlir) searches and scores
candidate schedules only. The lift does not import the experiment modules.

Record each synthetic routine in a fresh directory. A capture runs the checked
routine once inside `llvm_irbridge.record`. Each numbered directory holds one
compiler call in execution order: `input`, `command.json`, `stdout`, `stderr` and
`result.json`. A stage is a call of `mlir-opt` with a pass pipeline. Its number is
its directory name, its baseline is `stdout` and `Pipeline.of(argv)` gives its passes.
The calls of `mlir-translate` and `di-state` are recorded between the stages. The
standalone EmitC verification process has its own entry point.

```sh
for case in timer opcode_dispatch pointer; do
    PYTHONPATH=tools python -m lab.experiment capture "$case" "build/lab/$case"
done
PYTHONPATH=tools python -m lab.experiment compare build/lab/timer/0 build/trace --omit
PYTHONPATH=tools python -m lab.dataset build/lab/* --out build/stages.jsonl
PYTHONPATH=tools python -m lab.schedule build/stages.jsonl --stage 0 --budget 2000 \
    --holdout pointer --out build/schedule.json
PYTHONPATH=tools python -m lab.study build/stages.jsonl build/schedule.json build/study
```

The JSONL has one row per case and stage. It includes the absolute snapshot
directory, pipeline text, case metrics and two profiles. Each profile gives a SHA-256
digest, operation counts, loads and stores by original instruction address,
function and block counts and successor edge count. Retain the local snapshots
for replay. Inspect `report.json` in the trace directory to see which pass changes
a site. Omit `--omit` for prefix comparisons. Use `--pc 0x1000` to restrict counts
or `--pipeline canonicalize,cse --check 0` to replay a proposed sequence on
the saved synthetic case. The CLI also accepts a retained corpus via
`capture NAME DIR --suite FILE`.

For a real program wrap its existing checked translation in
`with llvm_irbridge.record(directory):`. Replay the same driver inside
`with llvm_irbridge.substitute(directory / "0", MLIR.module(*names)):` with the
pass names of the candidate. Substitution verifies both input and arguments at that stage.
Keep source material and captures local.

## Native pass diagnostics

Run `PYTHONPATH=tools python -m lab.experiment capture timer build/native --native`
to add pass timing and IR dumps to each optimizer’s `stderr`. Recording runs each
pipeline in its own `mlir-opt` process and materializes the lowering pipe. Normal
compilation runs pipelines in the MLIR reader and streams the pipe. Replay one
trusted call in the original compiler environment with
`llvm_irbridge.replay("build/native/0")`. Replay runs the recorded command
without the diagnostic flags. Rebuild `di-state` from the installed package to
enable native tracing and version checks.

## Search and validation

Choose one stage with a common flat module pipeline and distinct inputs. Reserve entire
program families for validation using repeated `--holdout` IDs. Search first
checks that production reproduces the recordings. It explores sequences of
existing passes in order of length, allowing repeats and collapsing prefixes
that print identical IR across the current examples. The smallest training
module seeds the search. Each training disagreement adds a witness and starts
the search again with cached results. Held-out cases test the frozen proposal.
A mismatch or exhausted optimizer budget returns a nonzero exit and a report.

Use `--reduce` for a faster first experiment. It preserves order and removes
one invocation at a time until every remaining invocation has a training
counterexample for its removal. The result can depend on deletion order.

The development dependency `stoneburner-mlir==0.3.2` freezes the arms, snapshot digests, optimizer version and adapter
sources in a development plan before rerunning comparisons. Each program
protects exact printed output and pass count independently. The batch includes
rejected proposals and uses single omissions if search exhausted its budget.
Use a fresh study directory for each run. Consult `summary.json` for nominations,
`pipelines.json` for distinct schedules, `result.json` for the Pareto frontier and failures and `ledger.sqlite` for paired evidence.

A match only establishes agreement on these snapshots. Printed IR can hide
internal optimizer state. Fewer passes need not reduce time. A production change
still requires independent checked replay, storage metrics, size and timing.
Changes designed to improve the resulting IR require a different objective
and a semantic oracle. The exact-output study rejects those changes.

## Evaluating the generated program

Add `--replay` to assess the search proposal through the checked C lift, even
if exact comparison rejected it. Supply one or more `--sequence` options to
compare additional MLIR passes by name. The report argument is optional when
proposing sequences directly.

```sh
PYTHONPATH=tools python -m lab.study build/stages.jsonl build/schedule.json build/checked --replay --omit-groups
PYTHONPATH=tools python -m lab.study build/stages.jsonl build/alternatives --replay \
    --sequence canonicalize,mem2reg,inline,symbol-dce,sccp,cse \
    --sequence canonicalize,mem2reg,inline,symbol-dce,canonicalize,cse,sccp
```

`--omit-groups` tests the main stage without each of promotion, inlining and symbol cleanup, simplification, and constant propagation with cleanup. The remaining groups keep production order. Equivalent schedules share the first label.

Replay mode checks the proposal and explicit sequences. With an exhausted
search and no explicit sequence it checks individual omissions. Production
must reproduce the snapshot. Each alternative runs at the same stage with
the same input and the same number of play calls. A failed replay excludes the whole challenger from nomination and records the failing case.
A production failure or changed capture invalidates the comparison.

Replay checks verification and compares `memory_regions`, `memory_bytes`,
`text_bytes`, `block_visits` and pass count. Memory counts describe the lifted
address intervals, including gaps covered by an indexed access. See
[SMC measurements](smc-scenarios.md#checking-regressions) for the scope of
the compiled measurements.

`summary.json` reports nominations and losses per program. `measurements.jsonl`
records actual measurements and errors. Exact printed output and thread CPU
nanoseconds for one uninstrumented play sequence are diagnostics in replay
mode. Short synthetic timings are noisy. Confirm speed changes by interleaving
repeated full-length runs on the same CPU.

For private programs pass `replay=driver` to `study.compare(rows, report, root,
replay=driver)`. The driver receives a dataset row, runs its original checked
translation, raises `AssertionError` on any mismatch and returns the integer
metrics from `smc.metrics.measure`. Additional JSON diagnostics are retained.
The adapter handles stage substitution. Include the play count in the capture
metrics and keep the driver in a source file so the plan records its digest.

## Automated discovery with Stoneburner MLIR

Run discovery, dependency checks and validation in one command. This example
searches up to three optimization groups, freezes a proposal and checks its
generated program. The production compiler stays unchanged.

```sh
PYTHONPATH=tools python -m lab.study build/stages.jsonl build/group-study \
    --budget 500 --group-depth 3 --holdout pointer --explain --replay
```

`search.json` records training witnesses, failed holdouts, optimizer calls
and the proposal. Each probe removes an individual pass or swaps adjacent
passes. The reported case is the first training input whose output changes.
A null case means that probe preserved the training observations. Interactions
can change the result when several removals are combined. Budget exhaustion
can leave optional probes incomplete.

Use `--reduce` instead of `--group-depth` for deletion minimization. Without
either option the search works at individual pass granularity. Count optimizer
calls separately from full checked replays. A proposal that missed an exact
holdout match is still eligible for the semantic study. Reserve fresh inputs
for final confirmation.

To compare storage and execution costs, allow different IR outcomes. The following
command replays up to eight distinct training outcomes, including the empty
sequence if available.

```sh
PYTHONPATH=tools python -m lab.study build/stages.jsonl build/explore \
    --budget 500 --group-depth 3 --holdout pointer --explore 8 --replay
```

In exploration mode pass count is diagnostic so longer pipelines can qualify.
The study compares measured outcomes on all cases. Inspect the recommended
frontier, failures and per-case regressions before adopting any proposal.
Use a new directory if the inputs, evaluator or toolchain change.

The [shared discovery engine](https://github.com/anarkiwi/stoneburner-mlir/blob/main/docs/corpus.md)
owns the state graph, witness refinement, proposal generation and probes.
The adapter supplies the capture identities, group definitions, optimizer
and semantic evaluator. For a private driver, call `schedule.search` or
`schedule.explore` and pass its report to `study.compare` with your replay
callback. Preserve the search report alongside the study output.

# Comparing MLIR pass schedules

Install the development dependencies and the C lift toolchain. Record each
synthetic routine in a fresh directory. A capture runs the checked routine once.
The numbered directories hold the input, production output and arguments for
each direct invocation of `mlir-opt`. LLVM and shell pipelines are outside this
instrumentation.

```sh
for case in timer opcode_dispatch pointer; do
    python -m deity_informant.cgen.experiment capture "$case" "build/lab/$case"
done
python -m deity_informant.cgen.experiment compare build/lab/timer/0 build/trace --omit
python -m deity_informant.cgen.dataset build/lab/* --out build/stages.jsonl
python -m deity_informant.cgen.schedule build/stages.jsonl --stage 0 --budget 2000 \
    --holdout pointer --out build/schedule.json
python -m deity_informant.cgen.study build/stages.jsonl build/schedule.json build/study
```

The JSONL has one row per case and stage. It includes the absolute snapshot
directory, flags, case metrics and two profiles. Each profile gives a SHA-256
digest, operation counts, loads and stores by original instruction address,
function and block counts and successor edge count. Retain the local snapshots
for replay. Inspect `report.json` in the trace directory to see which pass changes
a site. Omit `--omit` for prefix comparisons. Use `--pc 0x1000` to restrict counts
or `--pipeline canonicalize,cse --check 0` to replay a proposed sequence on
the saved synthetic case. The CLI also accepts a retained corpus via
`capture NAME DIR --suite FILE`.

For a real program wrap its existing checked translation in
`with experiment.capture(directory):`. Replay the same driver inside
`with experiment.substitute(directory / "0", passes):` with a list of optimizer
flags. Substitution verifies both input and arguments at that stage.
Keep source material and captures local.

## Search and validation

Choose one stage with a common pipeline and distinct inputs. Reserve entire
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

The development dependency `stoneburner-mlir==0.1.0` freezes the arms, snapshot digests, optimizer version and adapter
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
python -m deity_informant.cgen.study build/stages.jsonl build/schedule.json build/checked --replay --omit-groups
python -m deity_informant.cgen.study build/stages.jsonl build/alternatives --replay \
    --sequence canonicalize,mem2reg,inline,symbol-dce,sccp,cse \
    --sequence canonicalize,mem2reg,inline,symbol-dce,canonicalize,cse,sccp
```

`--omit-groups` tests the main stage without each of promotion, inlining and symbol cleanup, simplification, and constant propagation with cleanup. The remaining groups keep production order. Equivalent schedules share the first label.

Replay mode checks the proposal and explicit sequences. With an exhausted
search and no explicit sequence it checks individual omissions. Production
must reproduce the snapshot. Each alternative runs at the same stage with
the same input and the same number of play calls. A failed replay excludes the whole challenger from nomination and records the failing case.
A production failure or changed capture invalidates the comparison.

The protected coordinates cover verification, unclassified globals and fields,
unlifted operands, raw I/O sites, mutable bytes and globals, classified bytes,
executable bytes, instrumented block visits and pass count. Classified byte
coverage is conservative. Eliminating storage can reduce it, so inspect such
losses before deciding whether the new program is preferable.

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

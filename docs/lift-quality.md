# Lift quality scorecard

Use a native build with the [test dependencies and LLVM tools](testing.md),
GCC with UBSan, and matching gcov. Keep the host, compiler, device model
and input population fixed for paired measurements. The default measures
all eight synthetic init/play routines.

```sh
export OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2
python -m deity_informant.smc.scorecard --out build/quality-base --workers 4
python -m deity_informant.smc.scorecard --out build/quality-next \
    --baseline build/quality-base/measurements.jsonl --workers 4
```

Use a new directory per run. [Gateburner](https://github.com/anarkiwi/gateburner)
reuses worker processes. Each workload stays on one worker from input loading
through certification, translation, replay and scoring. Each replay releases
its generated shared library before the worker takes another job.
The parent flushes one row per completed workload to `measurements.jsonl`.
`summary.json` contains distributions, pooled rates and paired changes.
Use `--input FILE.jsonl` to summarize existing rows without compiling.
A nonzero exit signals a failed check, invalid input or unmatched cohort.
Structural changes and timing differences are reported independently.

The synthetic C64 cases use the [machine profile](machine-profiles.md) exported
from Vagrant Moses for device windows, register names and repeated fields. `c_named_io_writes`
and `c_named_io_reads` count calls with a named constant in the address
expression in the generated C body. Their denominators are `c_io_writes`
and `c_io_reads`. These source counts exclude the replayed initializer in
the data header. The inventory tracks register recognition separately.
`c_updates` counts prefix and postfix updates, including loop counters.

## Ordered device transfers

The machine adapter can provide `Named.part` with a logical field name,
width, shift and byte mask. Each byte contributes
`(byte & mask) << shift`. The C64 adapter takes these values from
Vagrant Moses `regnames.value_part`. A field name identifies one register
family within one bank. A group index or proven selector identifies the
instance. Register spelling alone cannot authorize a combined transfer.

DI compares projections of pure MLIR values using bitwise equality,
constant shifts, truncation and zero extension. It selects a word only
when the helper can reproduce both complete bus bytes, including any
unused bits. A helper keeps the original byte order, bus cycles and
associated state stores. A `from_state` helper leaves the second load
after the first write so the device callback can affect it. These
helpers have no word parameter and are counted separately from
`c_ordered_word_write_calls` when reviewing the source.

## Batch controls

For a manifest of local files, run

```sh
python -m deity_informant.smc.scorecard --manifest workloads.csv --root /data \
    --out build/quality --workers 4 --window 8 --profile-dir build/profiles
```

* `--workers N` (also `--jobs N`) caps the number of processes. The default
  follows CPU affinity and cgroup quota. Lower it when compiler subprocesses
  or large lifts compete for memory. Gateburner limits native library
  threads to one per worker.
* `--window N` limits outstanding jobs, including results waiting for earlier
  inputs. It defaults to twice the worker count. The scorecard writes in
  completion order and sorts by workload identity for summaries. It keeps
  the manifest and result rows in memory for validation and aggregation.
* `--profile-dir DIR` retains Gateburner job and worker diagnostics. Use
  `gateburner status` with the path printed at startup to inspect a run.
  Without this flag profiles are temporary.

The same `deity_informant.batch` runner handles
`deity_informant.smc.corpus`, `deity_informant.cgen.dataset` and the tools
`analysis_snapshot.py capture`, `smcgen.py`, `fuzzsweep.py`, `cmetrics.py`,
and `cclones.py`. Ordered reports retain input order. Fuzz sweeps
sort failures by seed. Single-worker runs execute inline unless profiling
is requested or the scorecard needs a separate worker for memory measurements.

## Profile a program

Wrap certification and translation in `profiling.measure()` to collect
inclusive seconds, call counts, native phases, table extents and facts.
The profiler temporarily instruments Python functions. Run concurrent
measurements in separate worker processes.

```python
from deity_informant import profiling
from deity_informant.smc import exercise
from deity_informant.smc.playroutine import cases

with profiling.measure() as clock:
    report = exercise.exercise(next(iter(cases())))
print(clock.report(), clock.native, clock.cost)
```

For a prepared image, `exercise.prepare` returns a certified
`cgen.Translation` for the play entry. Pass the initial accumulator, loaded
range, volatile ranges, device model and any declared tables explicitly.
Omit the call count to certify every call. Use `exercise.program` with a
positive count and `score=True` for a checked replay.

## Inputs

* `--suite FILE.json` reads the retained cases of a [schema 3
  corpus](smc-scenarios.md#checking-regressions). The source and origin
  identify the program. Use the corpus replay command separately to
  check signature stability.
* `--input FILE.jsonl` reads measurements from any compatible producer.
  The workload key is the input digest, initial state and call count.
  The existing JSON and CSV fields `song` and `songs` identify the state
  and the number of available states.
* A file-format adapter can call `scorecard.main(argv, manifest=loader)`.
  This enables `--manifest FILE.csv --root DIRECTORY`. The worker calls
  `loader(path, row)` to verify the digest, prepare an image and return
  the report from `exercise.program`. The adapter owns file parsing and
  hardware selection. For PSID workloads use the
  [sidlifter](https://github.com/anarkiwi/sidlifter) commands
  `sidlifter-scorecard` and `sidlifter-liftime`.

## Correctness and coverage

Each workload initializes with the selected accumulator and runs play
with zero. Ordered volatile reads and writes must agree with the reference
for every checked call. A second process runs separate binaries with
nonrecovering undefined-behavior checks and GCC coverage. Both compare
RAM after init and every play. The first mismatch gives the call, address
and values. Counts report the workload once across instrumentation modes.

* `live_bytes` comes from the selected certificate's live data set. These
  are read/write bytes that some call loads before storing. This excludes
  volatile memory and the certificate's excluded stack page. Self-modified
  instruction fetches alone do not establish live data.
* `checked_live_bytes` counts distinct addresses. The audit checks each
  mapped copy, including immutable representations. It uses half-open
  `access_runs` of dense objects, explicit lane addresses, window origins
  and member offsets from the [inventory](portable-inventory.md).
  A gap inside an object's bounds can belong to another object.
  Unmapped live addresses fail the workload. The measurement row lists
  them under `unmapped_live_addresses`. The summary groups failures under
  `failure_counts`, distinguishing `unmapped_live`, `missing_symbol`,
  `ram_mismatch` and external tool failures. An incomplete mapping alone
  does not establish a value mismatch.
* `blocks` and `edges` are GCC's blocks and reported branch edges for the
  optimized C source file. Only the lift is instrumented. Header code and
  the harness are excluded from these totals. Covered blocks executed at
  least once and covered edges had positive counts. `guard_line_coverage`
  measures execution of source lines guarding traps. `guard_pc_coverage`
  measures guard metadata whose originating machine PC ran. Neither
  establishes that a trap arm fired. Any actual trap fails the replay.
* `projected_sites` counts certified instruction and direction pairs with
  a nonempty exported address set. `exact_address_sites` counts matches.
  `excess_targets` and `omitted_targets` sum set differences by site,
  excluding missing projections. The comparison separates indirect
  pointer bytes where the certificate supplies distinct slots.

## Interpreting results

The [semantic counters](quality-semantics.md) and [C syntax and control
flow counters](quality-structure.md) extend the [existing replay
metrics](smc-scenarios.md#checking-regressions). The site totals describe
surviving candidates. Check their denominators when compiler passes change.
`*_visits` weights each site by reference play visits to its distinct
source PCs. One PC may contribute to multiple sites. Unmapped sites
contribute to `*_without_pc`. These weights describe machine activity,
independently of how many host instructions survived optimization.

`text_per_pc` and `statements_per_pc` use distinct executed play addresses.
`blocks_per_instruction` uses trace-pc callbacks and dynamic reference
instructions over init and play. `cpu_ns_per_play` times an uninstrumented
play sequence after init. `bytes_per_live_byte` divides physical mutable
storage by certified live bytes. `process_peak_kib` is the Linux worker's
peak resident size through the initial replay and size measurements,
excluding child processes. Gateburner resets the Linux RSS high-water mark
at each job where the kernel permits it. Resident allocations from prior
work remain part of the worker's footprint. If the reset is unavailable,
the peak covers the worker's lifetime. Keep the same worker configuration
for paired runs. Translation, phase and native timings overlap.

For each measured key the summary gives sample size, zero count, mean,
median, P90, P95, P99 and extremes. Counts have totals. Ratios show their
pooled numerator and denominator and omit inputs with no eligible sites.
If every input has a supplied player identifier, `player_mean` gives each
player equal weight after averaging its eligible workloads. No player
identity is inferred from filenames.

A baseline must contain the same unique (SHA-256, song, plays) triples.
Failed rows stay visible in `failed`, `new_failures` and `fixed`. Only
successful rows with the metric in both runs contribute to paired changes.
The summary gives increased, decreased and unchanged counts, plus improved,
regressed and worst input where a direction is defined. Legacy JSONL rows
with a verified `calls` count support shared metrics only. Missing historical
checks supply no coverage evidence. A replay establishes agreement only
for the states, calls and observable data checked.

## Paired readability

The source metrics include [temporary lifetimes, single-use helpers, word
continuity, field accesses and effective address complexity](quality-structure.md).
An inventory word recognized by the lifter can still be split and joined
on a loop backedge in C. Compare `loop_rejoins_per_pc` and `rejoin_fraction`
with `word_recovery`. The per-PC costs use distinct executed play PCs,
including for source bytes, temporaries, expressions and helper counts.

`io_bus_read_sites` and `io_bus_write_sites` count bus-only inventory
operations. The corresponding `io_data_*` counts cover data operations.
When explicit roles are unavailable the scorer uses the CPU provider's
bus classifications across all recorded opcode variants and copies. An
ambiguous direction, missing opcode or missing PC contributes to
`io_unknown_*`. A C call with an unused result can still be a data read.

Each metric reports missing observations among strict passes. Empty
populations have no rate. With a baseline, `paired_before` and
`paired_after` are means over identical eligible workloads for that
metric. `regressions.csv` records directional changes and new failures,
keyed by digest, song and play count. Interpret timings separately from
syntax changes. A fall in the number of functions can increase the maximum
statements per function. Inspect both the per-function maxima and whole
translation counts.

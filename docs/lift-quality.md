# Lift quality scorecard

Use a native build with the [test dependencies and LLVM tools](testing.md),
GCC with UBSan, and matching gcov. Keep the host, compiler, device model
and input population fixed for paired measurements. The default measures
all eight synthetic init/play routines.

```sh
export OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2
python -m deity_informant.smc.scorecard --out build/quality-base
python -m deity_informant.smc.scorecard --out build/quality-next \
    --baseline build/quality-base/measurements.jsonl --workers 4
```

Use a new directory per run. Each worker measures one input, then exits.
The parent flushes one row per completed workload to `measurements.jsonl`.
`summary.json` contains distributions, pooled rates and paired changes.
Use `--input FILE.jsonl` to summarize existing rows without compiling.
A nonzero exit signals a failed check, invalid input or unmatched cohort.
Structural changes and timing differences are reported independently.

## Inputs

* `--suite FILE.json` reads the retained cases of a [schema 3
  corpus](smc-scenarios.md#checking-regressions). The source and origin
  identify the program. Use the corpus replay command separately to
  check signature stability.
* `--manifest FILE.csv --root DIRECTORY` reads local flat PSIDs using
  pypsid. Supply columns `path,sha256,song,plays` and optionally `player`.
  Each row selects a one-based subtune and a positive number of play
  calls. Repeat a digest with different songs to measure alternate states.
  `states_checked` counts distinct passing (digest, song) pairs.
  `states_available` sums header subtune counts once per file digest when
  all are known. Keep input files and generated code private.
* The PSID runner requires an explicit play address and a payload fitting
  in 64 KiB. It uses flat RAM, the volatile interval $D000 through $DFFF,
  and the synthetic runner's SID names. It does not simulate a banked C64,
  interrupt scheduling or a host-specific device model. For other models
  call `smc.exercise.program` with `devices`, `volatile` and `score=True`.
  For a single synthetic case use `smc.exercise.exercise(case, score=True)`.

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
excluding child processes. Translation, phase and native timings overlap.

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

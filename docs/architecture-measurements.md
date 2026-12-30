# Measuring the two analysis paths

**Keep both query contracts. Test reuse of native value-set analysis across lifts first.** The largest measured cost is discovery inside DI. The most actionable precision loss is at the handoff of immutable data to the table analysis. These findings inform the [migration plan](architecture.md) and [source comparison](architecture-analysis.md).

## Scope

The measurements use DI Python at `8e6dcd4` with the DI 0.101.0 native extension, Linux x86-64, Python 3.13.5, cloudchaymber 0.24.0, Jennings 0.58.0, awhbitahl 0.20.1 and darc-cyty 0.13.2. DI's Rust manifest pins cloudchaymber 0.22.0. The native extension came from the release environment. Rebuild from the locked source for the migration baseline. The synthetic comparison also returned the same set cardinalities with the 0.22.0 Python wheel.

The native lift discovers the program, handles code mutation, plans functions and produces executable P-Code. The subsequent range query starts with an existing program, reconstructs its graph and answers an index question. The measurements price each stage. They cannot establish which implementation is faster on the same solver problem.

## Controlled comparison

Run from the DI checkout with the native extension and development dependencies installed.

```bash
python tools/compare_ranges.py --repeats 25
pytest -q tests/test_compare_ranges.py tests/test_valuesets.py
```

The [tool](../tools/compare_ranges.py) assembles ten small inputs with Jennings. Each probes a fixed absolute base plus X. Record X immediately before every probe on a fresh Jennings machine for each of the 256 possible input accumulator values. Include all loop visits. This covers that input domain with the fixture's other initial conditions. It does not enumerate all CPU states.

DI's addresses convert to indices by subtracting the base. The default query uses the same `of_lift` projection, call renumbering and entry decimal policy as DI. The last comparison changes only the memory oracle to include the fixture's immutable non-instruction bytes. Warm up once, then time 25 measured repetitions per case. Exclude assembly, reference execution and the extra oracle comparison from phase timing. Fail if a reported set drops a witnessed value or changes across repetitions. A missing address-set result is recorded as null.

| Probe | Jennings values | DI values | Default range values | With immutable data | Lift µs | Graph conversion µs | Index query µs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Mask | 8 | 8 | 8 | 8 | 5,036 | 128 | 278 |
| Stride | 8 | 8 | 8 | 8 | 5,269 | 162 | 352 |
| Branch | 7 | 7 | 7 | 7 | 4,700 | 137 | 360 |
| Exclude 21 from 0–127 | 127 | 128 | 127 | 127 | 4,808 | 136 | 398 |
| Exclude 21 from 0–63 | 63 | 63 | 63 | 63 | 4,686 | 136 | 372 |
| Helper call | 4 | 4 | 4 | 4 | 4,696 | 147 | 292 |
| Stack | 4 | 4 | 4 | 4 | 4,396 | 130 | 324 |
| Table selector | 3 | 3 | 256 | 3 | 4,389 | 127 | 391 |
| Store and XOR | 1 | absent | 256 | 256 | 5,566 | 124 | 391 |
| Loop | 4 | 4 | 4 | 4 | 5,426 | 140 | 302 |

Times are medians rounded to the nearest microsecond. Use these fixtures to check behavior. Their timings are too sensitive to fixed costs to set release thresholds.

**Table selector.** The immutable bytes hold 2, 7, 11 and 2. DI includes all four addresses in `lift.code`. In cloudchaymber, `flow.graph.Graph.of_lift` populates constants only across instruction spans. `ranges.of_lift` builds `CodeOnly` without a data map. The indexed read therefore loses the selector values. Supplying each known byte via `CodeOnly.data` produces exactly {2, 7, 11}. Preserve both instruction constants and immutable data in the new graph contract. Keep compatibility mode until that change is tested separately. In a real program require proof of immutability across every relevant state, mapping, store and interrupt. Never infer a singleton from the initial image alone.

**Excluded interior value.** Mask the input to seven bits, copy to X and skip the read when X is 21. The index solver retains the hole. DI's address projection includes 21. Reducing the input to six bits makes both exact. This is consistent with the 64-member limit on DI's capped value sets and the inability of an interval to represent an interior hole. Preserve exact exclusions in the new full-byte query. Increasing a global limit would also affect unrelated transfers.

**Store and XOR.** The accumulator is stored to RAM and XORed with the same location before indexing. In this closed fixture X is zero. The default range oracle treats interference conservatively. Supplying immutable bytes does not establish equality across a mutable store and reload. A future refinement would have to prove no intervening write, alias or device effect and preserve the value relation. Missing DI output here means no exported address set. Treating it as an empty set would be unsound.

## Application sample

Use the existing 1,000-program cutover manifest, sorted by the SHA-256 of each input, and select the first 100. Verify each digest. Use its original state label and call count, `provenance.starts`, `runfacts.certify`, the host device model and its sensitive addresses. Run `cgen.lift` with the initialized state, replay prologue, detected layouts, no synthetic expansion and the certified proof. Process one program at a time. Neither source assets nor their translated code belong in public fixtures.

Compare the actual query outputs consumed by DI. In the returned `Program`, consider `ranges` entries for fixed three-byte LDA absolute-X or absolute-Y instructions (opcodes BD and B9 in hex). Require all three instruction bytes in `constant`. Convert the index values to physical addresses with 16-bit wrapping. Expand the half-open runs in `addr_sets[(pc, False)]`. Compare each with the nonempty certified read set for that instruction. Count absent or empty DI projections separately. Two passes over the same sample gave identical per-program category counts.

| Relationship | Sites |
| --- | ---: |
| Equal sets | 2,045 |
| DI strict subset | 2,229 |
| Range query strict subset | 21 |
| Neither contains the other | 4 |
| Comparable total | 4,299 |
| Additional candidates without a nonempty DI projection | 2,641 |
| Comparable sites missing a certified read on either side | 0 |

All 4,299 comparable sites had a certified read. The range projection comes from the initial lift. The final DI projection can use different assumptions, including run evidence. These figures describe precision at the consumer boundary. They cannot justify automatically intersecting results, replacing either solver or generalizing to unobserved inputs. A follow-up on the 12 programs containing the 21 range wins and four incomparable sites found identical native projections before and after re-lifting for all 25. One range win excluded zero after a four-bit mask and a branch. All four incomparable reads came from one program. DI retained 0–127. The range solver retained every byte except 21, with the comparison and branch as its reason. This motivated the two synthetic exclusion tests. The four incomparable sites are priority fixtures for B0. Store both premise sets and rerun from the same frozen graph before attributing a difference to a transfer function.

### Timing breakdown

Record `Program.times` and `Program.lifts`. Wrap `ranges.of_lift`, `ranges.index_ranges` and `wholeprog.lift` with a monotonic timer. Drain `wholeprog.phase_times()` immediately before and after each native call. Exclude initial-state generation, certification, MLIR generation, C compilation and replay. The table shows summed seconds over the 100 programs with the native phase instrumentation enabled.

| Stage | Seconds | Includes |
| --- | ---: | --- |
| Native phase as recorded by DI | 85.77 | Both lift calls and preparation |
| First native invocation | 42.72 | Discovery 37.51, including VSA 36.26 |
| Second native invocation | 42.83 | Discovery 37.62, including VSA 36.36 |
| Table phase as recorded by DI | 13.76 | Graph conversion 0.28 and range query 4.45, plus layout and associated work |

The nested rows overlap. The two outer phases total 99.53 seconds. VSA accounts for 72.63 seconds, about 73% of those phases. An earlier run without per-invocation native timing recorded 87.32 seconds for native work and 14.30 for tables. No speedup has been measured.

### First optimization experiment after baseline capture

Every sampled job invoked the native lift twice. In all 100 the second call supplied nonempty field information and no overrun-store guards. The field map affects `inst.rs` copy compatibility. In `layout.rs`, the discovery extension callback can change coverage via `coverage.rs:Runs::classes`. Reusing the final graph without checking these inputs risks losing paths.

1. In DI `crates/di-lift/src/lib.rs:lift_banked` identify the per-call `vsa::Solves` allocation. Add session-scoped counters for attempts, hits, recomputations, evictions and retained bytes. Compare full `vsa/solver.rs:Asked` keys across calls before assuming the two runs repeat work. Count key construction separately.
2. Scope an experimental session to one `cgen.program.lift` via the binding in `crates/di-py/src/wholeprog.rs:lift_program`. Keep an independently callable cold path. Re-enter discovery, coverage, folding, guards and planning on every call. Reuse only fully equal VSA subproblems. Audit all omitted fields of `Asked::new` for assumptions previously constant within a call, including state order, mappings and evidence. Discard the session on incompatible scope.
3. For every hit compare with a cold solve in validation, including variant writes, meets, diagnostics and returned values. Vary image, entries, devices, observed paths, field assignment, held bytes, guard and mapping individually. Check the warm result against a fresh whole lift even when the key changes.
4. Compare paired totals and peak resident memory on the same inputs in alternating order. Retain the mechanism only with a repeatable end-to-end benefit and exact behavior. If keys rarely match, use the counters to identify which premise changes. Do not weaken the key to improve the hit rate.

The second call's 36.36 seconds of VSA is an upper bound on the measured time exposed to this experiment. A repeated phase name is insufficient evidence that any particular result can be reused.

### Field refinement results

The [field refinement session](wholeprog.md#reusing-solver-results-during-table-refinement) passed the three-way comparison on the same 100 inputs. Use the locked workspace with the optimized `dev-release` profile. Start each mode in a fresh process. Alternate cold-first and reuse-first by manifest position. Run a third mode with `_native.LiftSession(verify=True)` to check every hit by recomputation. Limit concurrency to six processes. Aggregate elapsed times across processes, excluding the diagnostic projection of native outputs. These are paired lift timings on a shared host. They exclude certification, C generation, compilation and replay.

| Measurement | Independent lifts | Session |
| --- | ---: | ---: |
| Sum of second native calls | 64.83 s | 30.11 s |
| Sum of complete `cgen.lift` calls | 161.87 s | 127.20 s |
| Median process peak RSS through the second native call | 157.1 MiB | 155.7 MiB |
| Largest process peak RSS through the second native call | 264.4 MiB | 265.8 MiB |

The sum of lift times fell 21.4% overall, 18.2% in the cold-first group and 25.0% in the reuse-first group. Of 100 programs, 96 improved. Both native calls agreed across modes on 25 output fields including functions, classes, pointer pairs, address sets, ranges, statistics and deoptimizations.

The initial lifts made 2,180 queries with 239 hits. All 2,180 refinement queries hit, touching 1,938 retained entries at least once. There were no scope invalidations or capacity evictions. The session spent 0.91 seconds building keys over both passes. Verification recomputed all 2,419 hits and compared the solver states, return data and ordered meets.

The memo remains allocated during layout. In verification processes the median decrease in allocator usage on dropping the session was 43.1 MiB and the maximum was 136.5 MiB. This estimates retained memory from glibc `mallinfo2` allocated and mapped bytes, including the scope and allocator effects. Peak RSS includes a cold memo during each native pass even with reuse disabled. Budget for the longer retention interval when scheduling concurrent translations.

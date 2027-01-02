# DI library migration record

DI uses the [standalone providers](stack.md). This document describes
the extraction boundaries and validation sequence. Track downstream cutovers
separately using the [retirement checklist](architecture-retirement.md).

The [design documents](design/README.md) describe the architecture as it stands, with a [critical review](design/review.md). This file is the migration record.

The [analysis study](architecture-analysis.md) compares algorithms and implementation seams. The [measurements](architecture-measurements.md) identify costs and a loss of table precision. The [evidence and memory work orders](architecture-evidence.md) map the source APIs to their replacements. The [retirement inventory](architecture-retirement.md) covers consumers outside DI.

## Architecture decisions

1. Maintain one CPU semantics provider and one worklist implementation. Retain both whole-program discovery and the full-byte index query. They have different inputs, objectives and precision. Export the discovered graph for the query. Port existing algorithms before changing transfer behavior.
2. Keep the coupled discovery loop in one Rust crate. Splitting reachable instructions, code writes, value flow and computed targets across Python package calls would require materializing partial solutions at each iteration.
3. Separate the execution evidence from the static conclusions. A proof about one initial state, driver and horizon has a different domain from a static upper bound for every retained branch.
4. Keep device models and the machine bus outside the CPU contract. Expose CPU-visible accesses and their actual backing objects separately. The 6510 port is an adapter concern. C64 hardware, video, ROM and chip mappings remain host concerns.
5. Retain the existing P-Code executor and Cranelift JIT in DI through the migration. Keep the boundary to `deity-informant-emitc` at executable MLIR alone. No new emitter input, `c-clearly` integration, generic arithmetic package or simultaneous JIT rewrite.

## Distribution boundaries

Each repository has the distribution name shown, with underscores for Python imports, and its own releases, CI and Dependabot. The second column lists direct Python runtime dependencies within this table.
`extra:package` marks a dependency enabled by that extra. Brackets select extras
on the dependency. Development requirements and self-references are omitted.
Analysis also links the Rust IR crate.

| Repository | Depends on | Owns | Must not |
| --- | --- | --- | --- |
| `deity-informant-ir` | | Typed operations, graph and access identities, snapshots and their codecs, the `Provider` and `Builder` bases, the instruction invariants, the reference interpreter and the provider conformance suite, structured programs and physical layouts as records | Hold CPU semantics or analysis algorithms |
| `deity-informant-6502`, `deity-informant-z80`, `deity-informant-6809`, `deity-informant-68000` | `deity-informant-ir` | One CPU's instructions as effects, its register file and reference fixtures | Emit MLIR or C, lift whole programs, import DI |
| `deity-informant-zcode` | `deity-informant-ir` `retrochipmap` `layout:dezorkify` `reference:dezorkify` | Z-machine instructions as effects, their host, and story layouts | Emit MLIR or C, run LLVM tools, lift whole programs, import DI |
| `retrochipmap` | | Machine address maps and story file layouts | Depend on DI |
| `dezorkify` | `retrochipmap` | The Z-machine story format, its decoder and disassembler, and the reference virtual machine | Depend on DI |
| `deity-informant-zil` | `deity-informant-ir` `deity-informant-zcode[layout]` `dezorkify` `llvm-irbridge` `retrochipmap` | ZIL source from layouts and structured programs, and its compiler | Decode instructions, lift |
| `deity-informant-analysis` | `nmos:deity-informant-6502` | Value domains, solver, static discovery, transfer resolution, induction, range and frontier queries | Require a CPU in the generic solver |
| `deity-informant-evidence` | `deity-informant-ir` `cpu:deity-informant-6502` `cpu:deity-informant-analysis[nmos]` | Observation, provenance, certification, taint, synthesis and evidence algebra | Draw static conclusions |
| `deity-informant-memory` | `deity-informant-ir` | Object recovery, layout, alias and record decisions, overrun and contradiction reports | Decode instructions |
| `llvm-irbridge` | | Reading and rewriting MLIR, and every LLVM and MLIR tool call through `Toolchain` and `Pipeline` | Know DI's records |
| `deity-informant-emitc` | `llvm-irbridge` | C99 from integer and control-flow MLIR | Read instruction effects |
| `deity-informant` | `deity-informant-ir` `deity-informant-6502` `deity-informant-analysis[nmos]` `deity-informant-evidence[cpu]` `deity-informant-memory` `deity-informant-emitc` `llvm-irbridge` `retrochipmap` | Discovery, whole-program lifting, guard placement, lowering to MLIR, orchestration and replay | Read MLIR that a provider produced, import a provider that no dependency or extra names, call LLVM tools other than through llvm-irbridge |

The Z-machine joins the lift only as instruction effects: `tools/zcode_lift.py` takes `deity_informant_zcode.ZMachine` through the [flat backend](instruction-programs.md#lift-a-z-machine-story). [tests/test_distributions.py](../tests/test_distributions.py) checks each dependency row against Python metadata. [tests/test_boundaries.py](../tests/test_boundaries.py) checks provider imports and MLIR ownership.

Use Rust libraries linked into one DI native extension for the hot path. A standalone Python wheel may build its own native binding. Exchange versioned data between separately built Python extensions. Never cast an opaque Python object to a Rust type from another wheel. Within the linked Rust application pass borrowed slices and immutable arenas. Keep serialization for checkpoints and process boundaries. Pin identical IR source and revision across the Rust dependency tree. Check for duplicate IR versions with Cargo's dependency tree.

The optional execution adapter implements IR service traits. Keep native observation and transition kernels beside the CPU runner when they need access to Jennings internals. Evidence schedules batches and checks their results. The compiled integration can link both sides in DI. Avoid a callback through Python per instruction. Importing the 6502 decoder must work without the optional execution environment.

## Contract to freeze in the first two changes

Use these records in the comparator before promoting them to a public API. Define schema version 1 and reject unsupported versions. Represent addresses and register identifiers as typed values. Use dense integer handles internally and structural keys at snapshot boundaries.

| Record | Minimum fields and invariant |
| --- | --- |
| Scope | CPU semantics revision, image digest, ordered start-state identities, entries and register assumptions, volatile and sensitive inputs, mapping and device behavior identity, driver, interrupts, call limit or closure proof. Missing identity invalidates reuse. |
| Instruction | Space, bank or mapping, PC, decoded variant including operand provenance, byte spans and operation sequence. Keep instruction identity distinct from a folded copy or an inlined occurrence. |
| Access | Instruction key, operation and access ordinals, read/write/fetch, role, width, effective-address expression, wrap modulus, index, base and backing identity. Preserve pointer byte reads separately from the final dereference. |
| Edge | Source variant, successor ordinal, edge kind, destination variant or unresolved target and reason. Keep call/return context and branch polarity through inversion. |
| Analysis result | Graph revision, premises, scope, abstract values, exact sets or conservative bounds, correlated alternatives, provenance and reasons. Unknown, empty and singleton zero have different encodings. |
| Memory input | Analysis revision, matching evidence scope, immutable masks and values by state, code and storage writes, access summaries, copies, induction and optional declarations. Keep logical views separate from allocated extents. |
| Correspondence | Original instruction/access keys for every output occurrence. Retain all contributing keys when folding or merging. A textual source location is a projection of this relation. |

Use the four [evidence records](architecture-evidence.md#work-order-1-freeze-the-evidence-contract). Keep the generic IR definitions small. Algorithms, mutable solver state, instruction templates, CPU register numbers and Python dictionaries from existing bindings are implementation details.

Serialize fixtures as JSON with sorted structural keys, ordered sequences and explicit tags for unknowns, empty sets, refusals and assumptions. Store blobs by digest locally. Exclude times, process IDs and allocation order. Reject graph, image, mapping and proof mismatches before joining. Invalidate affected analyses on any changed premise. Start with full invalidation, then permit incremental reuse only after proving equal results to a fresh solve.

## Work queue

Each row is a separately reviewable change or release. Complete predecessors before integrating a row. Use source paths in the linked studies relative to their pinned repositories. Port fixtures with source notices. Run the original projects read-only in a separate comparison environment. Do not publish temporary packages that wrap imports from an old project.

| ID | After | Destination and change | Exit evidence |
| --- | --- | --- | --- |
| B0 | Now | DI. Add `tools/analysis_snapshot.py` and `tests/test_analysis_snapshot.py` using the capture points below. Save reference inputs and outputs before moving source. | Deterministic fixtures, negative scope tests and paired baseline. |
| I1 | B0 | IR. Define records, Rust traits for instruction effects and batched execution, Python equivalents and deterministic codec. Port only generic operation/value types from `cloudchaymber-pcode/src/ir.rs`. | Cross-language round trips, unknown version rejected, no platform imports. |
| C1 | I1 | 6502. Port opcode source, generator, template instantiation, register and operand definitions, bit rules and reference interpreter. Keep `Slot::B1Inc`, `B2Inc`, page-one stack and page wrapping here. | All 256 opcode encodings agree on bytes, effects, flags, cycles, exceptions and access order. Rebuild generated tables reproducibly. |
| A1 | I1 | Analysis. Port the flow worklist, graph traversal, masks, strided ranges, byte bitmaps and known-bit operations. Exercise with a synthetic register file and separate I/O space. | Convergence, branch, meet, wrap, sparse set and call-context tests pass without installing 6502. |
| E1 | I1 | Evidence. Port pure records, observation joins, provenance, proof algebra and query methods per evidence orders 1–2. | Separate observation, proof and synthetic fixtures round-trip and reject scope confusion. |
| M1 | I1 | Memory. Implement `layout` and `declared` from frozen MemoryInput fixtures per evidence order 3. | Exact extents, aliases, overrun reasons, field membership and contradictions with no decoding imports. |
| C2 | C1 | 6502. Port the optional native execution adapter and access stream. Preserve snapshot/restore, device callbacks, cancellation and initialization. | Compare interpreter and Jennings effects and every slot on synthetic fixtures. |
| A2 | C1, A1 | Analysis. Port discovery, VSA, scalar evolution and dispatch as one mutually dependent implementation. Keep CPU-specific predicates behind the semantics provider. Compare at DI's existing `discover` boundary. | Graph, code cells, branch evidence, unresolved destinations and computed target correlations match. |
| A3 | A2 | Analysis. Port full-byte ranges, graph projection, summaries, frontier, unreachable and copy queries. First preserve the original code-only oracle. | Match every range and explanation, including absent and orphan states. Run the comparison tool. |
| E2 | C2, E1 | Evidence and 6502 adapter. Port native execution, orbit, taint and certificate producers. | Flat, banked, finite and closure evidence match. Worker count cannot affect semantics. |
| D1 | A3, E2, M1 | DI. Add adapters from IR to existing function planning and `Program`. Run old and new graph, evidence and layout paths on identical inputs in separate environments. | First and final lift snapshots compare equal independently. Existing CLI and JIT tests pass. |
| E3 | D1 | Evidence and DI. Wire synthesis, frontier and the second lift per evidence order 4. Preserve path exclusions and unproved access behavior. | Re-lift decisions, guard sets, traps and storage effects match with and without synthesis. |
| D2 | E3 | DI. Switch production to the new releases, migrate helpers, SLEIGH and tooling, remove old native implementations and direct dependencies. | Installed-wheel and source tests plus bounded replay pass. Record remaining transitive paths. |
| R1 | D2 and consumer releases | Apply the [retirement checklist](architecture-retirement.md). | No legacy dependency in clean environments, source generators, lockfiles, optional integrations or supported downstream products. |

A1, E1, M1 and C1 can proceed in parallel after I1. Work on the Jennings and downstream adapters can start once their individual providers are available. Keep the old DI release usable throughout. Resolve any dependency cycle at the consuming adapter before releasing it.

## B0 comparison harness

Run from the checkout with its matching native extension, development dependencies, LLVM tools and C compiler. Use one checkout per version. Save the first file in a private directory accessible to both. Each capture requires a new filename.

```sh
# Reference checkout
PYTHONPATH=. python tools/analysis_snapshot.py capture "$SNAPSHOTS/reference.jsonl"
# Candidate checkout
PYTHONPATH=. python tools/analysis_snapshot.py capture "$SNAPSHOTS/candidate.jsonl"
PYTHONPATH=. python tools/analysis_snapshot.py compare "$SNAPSHOTS/reference.jsonl" "$SNAPSHOTS/candidate.jsonl"
```

Both captures default to all nine synthetic programs in name order. To reproduce a subset, pass the same `--manifest cases.json` to both captures. The manifest is an ordered JSON array of unique fixture names from [analysis_cases.py](../tools/analysis_cases.py), for example `["pointer_pairing","patched_opcodes"]`. Case creation and execution use the dependencies in that checkout. A change to the proof can therefore appear at the input stage.

Each JSON line has a schema version, fixture name, image SHA-256, scope SHA-256, phase, zero-based ordinal within that phase and frozen data. Scope includes ordered states, settings, entry points, volatile ranges and calls. Byte strings are represented by length and digest. Non-string keys in `$sites` use JSON spelling. The reader checks the sequence including optional layout and repeated native phases. Comparison stops at the first change, with the field path and original instruction, opcode and access ordinal where present. For instance, a change to `discovery[1]` belongs to the refined lift. Compare inputs first and fix the earliest divergence before updating a reference.

The capture uses a context-local observer. Normal lifts skip graph copies. Version 1 requires exact site survival, generated text and source correspondence. A future change that merges sites must supply and validate the successor relation before relaxing that test. Snapshots contain executable text and initialized headers. Keep them private. The wire format belongs to this test harness until I1.

### Coverage requirements

1. Capture the inputs of `wholeprog.lift` after grouping options, and the raw fields in `cgen.program._FACTS`, starts, functions, jumps, opcodes, pointers, classes, guards and deopt reasons on return. Add test-only Rust access to discovery results before layout discards variants. Preserve the original copy and call maps before `_ranked` renumbers calls.
2. At `cgen.program.lift.layout_of`, capture the actual graph and memory oracle, index values and reasons, evidence projection and layout. Keep the first and subsequent native calls distinct. Capture synthetic exclusions and the reason for every re-lift.
3. Capture the final executable modules with `cgen.planner.capture`, then compare source correspondence, generated ABI and observable execution. Validate every expected identity or its explicit merged successor. Preserve headers per state. Identical formatting alone cannot establish parity.
4. Include one fixture each for masked indices, lookup tables, pointer pairing across calls, unknown stores, patched opcodes, banked RAM, guard failure, a retained branch beyond a certified range, and an unreachable branch. Change one input at a time to test scope rejection. Keep the comparator in DI until the libraries all consume the same record definitions.

## Solver reuse after B0

DI can [reuse equal value-set queries](wholeprog.md#reusing-solver-results-during-table-refinement) during field refinement. Preserve the cold path and the [session validation procedure](architecture-measurements.md#first-optimization-experiment-after-baseline-capture) when moving the solver in A2. Reuse must leave the B0 semantic records unchanged.

## Validation and rollback

For each row run targeted tests before workspace CI. Use the [analysis verification matrix](architecture-analysis.md#verification-plan) and [evidence verification matrix](architecture-evidence.md#acceptance-and-dependency-removal). Compare failures and refusals as well as successful results. Profile graph construction, solving, projection, transfers across bindings and peak memory separately. Accept behavior changes only in subsequent PRs with minimized witnesses.

Use the existing two disjoint 500-program samples for integration. Limit the combined run to 1,000 programs. Freeze image digests, state labels, execution horizons and device inputs. The DI cutover reference had 7,193,719 matching calls, 14,201 word joins and 162,986 indexed accesses. Check ordered effects, entry ABI, live bytes, trap behavior, paired provenance and missing identities per program. A count alone cannot detect a lost site replaced by a new one. Keep the corpus and executable snapshots private. Use synthetic fixtures in public CI.

On a mismatch, retain both records, minimize the input, write a regression test and fix the first divergent stage. Keep the previous package pins until that stage passes. After cutover roll back by restoring the last compatible manifest and lockfile together. Never silently retry a failed proof in a less restrictive mode.

## What this saves

DI's discovery, value analysis and dispatch area spans 11,872 source lines excluding embedded tests at the reference commit. That figure describes the review boundary. The actual removal depends on which implementations can be shared. Some state and device policy must stay in the application. The 3,741 lines of function discovery, folding, stack and layout span both analysis and compilation. Keep planning and specialization in DI initially. Count changes to the total maintained source across all replacements, including wrappers, and record duplicate solvers actually deleted. Moving a file by itself saves no maintenance work.

Defer the SMC scenario framework, generic arithmetic extraction and broad interpreter changes until the new path passes. Validate CPU independence with a small second provider using different register aliases, a different return convention and port I/O. A second full CPU implementation is outside this migration.

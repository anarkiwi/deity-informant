# Extracting execution evidence and memory layout

This is a migration plan. The target is a DI install that can trace, certify,
synthesize paths, infer storage and lift with no Python or native dependency on
awhbitahl, darc-cyty or cloudchaymber. Preserve the distinction between a trace,
a certificate for a specified set of calls, and extra paths explored for lifting.
Keep the original projects independently usable during the move. The companion
[analysis study](architecture-analysis.md) covers solver and CPU extraction.

## Reference implementations

Pin the comparison environments to these source revisions. Paths below are
relative to the named checkout. DI's dependency floors alone do not identify
the behavior under comparison.

| Checkout | Revision | Relevant dependencies |
| --- | --- | --- |
| deity-informant | `8e6dcd4a` | Python requires awhbitahl >=0.19, darc-cyty >=0.13.2 and cloudchaymber >=0.22. Cargo aliases `di-pcode`, `di-sem` and `di-flow` still point to cloudchaymber v0.22.0. |
| awhbitahl 0.20.1 | `a463ff96` | Python requires Jennings >=0.42, cloudchaymber >=0.22, NumPy, tqdm, NetworkX, pyelftools and coverage. Maturin builds `awhbitahl._native` with PyO3 0.30 and `abi3-py312`. |
| darc-cyty 0.13.2 | `5ee378ff` | Python requires awhbitahl >=0.8.10, cloudchaymber >=0.14.0, NumPy and tqdm. No native library. |

Both source packages require Python >=3.12. Preserve applicable Apache-2.0
license text, notices and source provenance when moving files. Record the source
revision and path for each move. Reuse the algorithms and their tests. Keep the
coverage plugin, ELF reporting, cost analysis and standalone presentation tools
outside the initial DI dependency closure. In particular, installing the evidence
library must not register a pytest plugin.

## Package contracts

The following names describe proposed APIs. Use the corresponding underscore
names for Python imports. Keep type definitions used across libraries in
`deity_informant_ir`. A producer supplies data to the next step through DI.
There is no need for the next library to import the producer.

| Distribution | Direct DI dependencies | Responsibility |
| --- | --- | --- |
| `deity-informant-ir` | none | Stable keys, records, scope, address spaces, access and analysis summaries, schema version and canonical encoding |
| `deity-informant-6502` | IR | Instruction lengths, access slots, effective addresses, register/flag and bit rules, stack and port behavior. Optional bindings own Jennings execution and native tables. |
| `deity-informant-analysis` | IR | Graphs, reaching definitions, copies, inductions and range analysis over supplied semantics |
| `deity-informant-evidence` | IR | Observation algebra, certification and synthesis scheduling, exactness records, comparisons and path joins over supplied execution services |
| `deity-informant-memory` | IR | Partitioning, record and cell decisions, mapped objects, declarations, extent queries, overrun diagnostics and synthesis bounds |
| DI | all five | Bind the machine and analysis services, select evidence, order the passes and apply the results to lifting |

Keep the IR leaf free of execution and layout logic. Use immutable snapshots
at public boundaries. Retain compact masks and the existing native hot loops
internally. Pass a decoded site summary with instruction span, operand bytes,
target, access direction, ordinal, kind, addressing form, index identity, base and effective
address relation. Pass analysis results keyed by the same site and code variant.
Represent the logical address, mapping and resolved backing store separately.
Include the address modulus and split wrapped intervals before partitioning.
The memory package can then consume resolved records without decoding opcodes,
constructing a processor or calling a range solver.

## Work order 1. Freeze the evidence contract

1. Export deterministic fixtures in the pinned source environment. Use small
   assembled programs and device callbacks with known answers. Save input state
   order, register assumptions, volatile and input intervals, entry, call counts,
   machine description, inspected fields and expected failures alongside results.
   Give each snapshot a schema version. Keep generated fixtures free of songs.
2. Move the records below into IR. Give each a distinct serialized tag. Sort
   sets and composite keys for comparison, preserve sequence order and retain
   the difference between absent information, an empty set and a zero value.
   Use arrays of key components for tuple keys. Keep timings out of equality.
3. Add conversions at DI's input boundary for existing trace dictionaries.
   Reject a mismatched tag at any proof-only interface. Preserve the current
   state-count check in `cgen.program._given`. Separately bind new certificates
   to ordered state identities, entry, inputs, call policy and machine mapping.
   Reject stale or reordered inputs in that stricter API. Current count matching
   alone cannot establish identity.

| IR record | Source | What it authorizes |
| --- | --- | --- |
| `Observation` | `awhbitahl.trace.Facts` | Witnessed starts, edges, writes, effective addresses, stack and device events. Missing events establish no exclusion. |
| `CertifiedFacts` with scope | `awhbitahl.facts.Facts` from `runfacts` | Run properties under the emitted assumptions and certificate, including any finite call limit per state |
| `SyntheticResult` | `synthresult.Synthesized` | Additional runs, their original state and register inputs, frontier sides and reasons, round, volatile ranges and supporting evidence |
| `PathFacts` | `synth.join` plus the original certificate reference and exclusions | Code, transfers and selected access facts for a lift. Never valid as a new playback certificate. |

Preserve `accesses[(pc, store)]`, `slots[(pc, store, slot)]` and
`bases[(pc, store, slot)]` with their respective address sets and
`(base, index)` pairs. Retain `state_slots`, `state_bases`, `states`, `executed`,
`edges`, `cells`, `scratch`, `fetches`, `heights`, `outputs`, `entry`, `driver`,
`assumed`, `proven` and `certificates`. Retain `banks`, `bank_accesses`,
`bank_fetches`, `bank_values`, `bank_bases` and `bank_jumps` with original key
order. Preserve `addresses`, `touches`, `reads`, `ran` and `summary` queries.

## Work order 2. Move the evidence producers

Use the following source entry points as the parity harness. Move CPU-specific
entry wrappers to `deity_informant_6502` optional adapters. Let DI inject their
services into `deity_informant_evidence`. Pass the whole state or batch to a
native runner to avoid calling Python for every instruction.

| Existing awhbitahl entry | Extraction and checks |
| --- | --- |
| `trace.collect(image, driver, max_cycles=10_000_000, progress=False, total=None, ea=False)` | Keep `Session.call` and `fold` with the driver. Move `union`, `for_bank`, `to_dict/from_dict` and `dumps/loads` to observation handling. Preserve entry order, SP, page-one activity, heights, entry ports, fetches, accesses, beams, drives, copy PCs and dropped copies, cart reads/copies and bank-qualified records. |
| `provenance.starts(image, init, volatile, accs=None, machine=None)` and `gather(image, states, volatile)` | Separate running init from combining `State(label, memory, io, stored)`. Keep state order, labels, I/O, free/kept bytes and `mask`, `values`, `same`, `with_states` queries. |
| `runfacts.certify(states, pc, volatile, limit=LIMIT, *, calls=None, workers=1, machine=None, inputs=(), timings=None)` | Keep the A=0 entry convention in the adapter. Dispatch to `planned.certify` for all calls, `played` for a count or per-state counts including `None`, and `banked.certify` for a machine. Reject count mismatch and flat inputs with a banked machine. Preserve duplicate states in results even when work is shared. |
| `runfacts.certify_entry(states, pc, volatile=(), values=False, *, limit=LIMIT, assumed=ASSUMED_ENTRY, calls=None, workers=1, inputs=())` | Preserve the caller's assumptions. Strip `VALUE_FIELDS` when `calls is None and not values`. Preserve `Unproven` and `Reads` failures, limits and progress reporting. |
| `facts.joined(parts, images=None, apart=False)` and `union(a, b)` | Move to evidence. Concatenate state records by default. `union` uses `apart=True` for corresponding states. An open placement in one input invalidates placements at that PC. Keep scratch only when compatible across touching inputs. Preserve unknown bounds, untouched image values and optional bank and height information. |
| `facts.footprint(facts, image)` and `song_data(facts, image)` | Have the adapter supply wrapped instruction spans including operands and fetched opcode variants. Compute loaded, stored and code masks once per image and evidence snapshot. Preserve `loaded & ~stored & ~code` for immutable data. Pass the masks to memory and DI. |

Move `planned` decision, model, proof and follow logic with `observe`, `compose`,
`components`, `statefacts` and `answers` in dependency order. Split each at the
first use of a machine register, bus, opcode table or native run. Keep exactness
method, checked transitions, prefix counts and assumptions in the certificate.
Require equal results with one worker and multiple workers, including failure
classification. No fallback from failed certification to observation.

**Native cut.** In `crates/awhbitahl-core`, `flow.rs` consumes
`cloudchaymber_sem::{BitRule, Kind}` and the opcode table. `slice.rs` and
`taint.rs` also use gate and bit rules. Move those semantics once into the 6502
core shared with DI. Check every opcode's inputs, flags, widths and effects
against the pinned table. Generate `facts.SLOT_TABLES` from the same provider.
Check slot counts, index selection, zero-page wrap, full-address wrap and the
pointer pair of indexed-indirect addressing. Keep `banked.Map(roms, io, pull, cut)`
and derived `views` in the adapter. Move execution-dependent parts of `answers`, `census`,
`compose`, `facts`, `orbit`, `planned`, `situations` and `ways` to the optional
Jennings adapter. Keep pure routines in `search`, `paged` and `period` independent
where their signatures permit. Replace both the core's `cloudchaymber-sem`
v0.22.0 edge and DI's aliases. Preserve `jennings-core` and `jennings-machine`
v0.58.0 behavior in the optional binding. Port `crates/awhbitahl-py` modules
`lib`, `banked`, `inputs`, `pages`, `search` and `split` and `native.py` register,
RAM, snapshot/restore, callback and cancellation contracts. Test the pure
libraries without the extension installed and test the adapter wheel separately.

## Work order 3. Replace darc-cyty's input dependencies

Build `MemoryInput` in DI using the original certificate and first lift.
Normalize the following inputs once. Do not carry a live `flow.program.Program`
subclass, a `banked.Map` or a callable device registry into a layout snapshot.

| darc-cyty source | Replacement |
| --- | --- |
| `program.py`, `report.py` | Replace awhbitahl footprint and song-data calls with supplied masks. Replace the cloudchaymber program superclass and memory, semantics and ranges imports with site and graph summaries. Preserve `executed_image` selection of a matching fetched instruction across starts, including wrap. Materialize names once. |
| `program.code_ranges` | DI supplies index ranges from the lift. For standalone usage have analysis compute the existing fallback using immutable code constants. Missing slots yield an empty range map and retain site-level access evidence. |
| `sites.py`, `cells.py`, `layout.py` | Replace `INDEXED`, masks and memory decoding with access records. Pass analysis copy relations explicitly. Keep slot identity even when two operands touch the same address. |
| `partition.py`, `records.py` | Supply induction results from analysis. Use a local disjoint-set primitive for partition operations or materialize equivalence classes before entry. Remove upstream `UnionFind` imports. |
| `transfers.py`, `typed.py` | Supply branch targets, instruction lengths and affected masks from the 6502 adapter. |
| `mapped.py` | Resolve `awhbitahl.banked.window` in the adapter. Preserve bank, slot, address, base, region and backing identity. Test addresses 0/1, device windows, reads from ROM and writes to underlying RAM. |

Move the partition, layout, records, declarations, mapped grouping and cell
algorithms into `deity_informant_memory`. Keep these entry contracts for parity
in DI's adapter, then call `memory.layout(input)` or `memory.declared(input, tables)`
from the orchestrator.

* `extents.layout(facts, images, entries, volatile, names, code=None, *, machine=None)`
  infers boundaries from the existing proofs and access reach. Preserve the
  reasons and tie order. Split mapped runs at holes, wraps and region changes.
  Keep banked fetch exclusions.
* `extents.declared(facts, images, entries, volatile, names, code, tables)`
  accepts a `Declaration` or `Declaration.from_json` input. Preserve tables,
  blocks, overruns and `Span` fields including stride, names, fields and views.
  A declared boundary does not erase a store beyond it. In DI, `tables=None`
  selects inference and `tables="none"` disables it. Require proof for declarations.
* Preserve `Layout.objects`, `patched(pc)`, `extent(pc, store)` returning
  `(start, end, stride, reach, base)` when known, and `overruns()` with
  `pc, store, base, past, reach, start, end`. Keep exclusive ends and separate
  reach. Suppress an optimization if an operand is patched or executed copies
  disagree, as in `cgen.optimizer.site_extent`.
* Preserve `cells.cells(lay, candidates=None)` results for scalars, structs,
  reasons, unread cells, mirrors and unmirrorable cells. Compare `objects`,
  `tables` and `synth_bounds` independently. Keep observed reports separate from
  certified extents. A trace ending at a byte does not prove a table ends there.

## Work order 4. Close the synthesis loop in DI

1. Preserve `wholeprog._facts` trace conversion and `cgen.program.jump_facts`
   filtering to computed or redirected transfers. `run_evidence` projects only
   those edges, fetched bytes at executed PCs from the selected paths, and
   heights from the original proof. Keep `underlay.flat`, `below`, `memory` and
   `port` at the integration boundary until banked parity passes.
2. In `cgen.program.lift` run the initial native lift on real evidence, compute
   index ranges with the entry decimal flag clear, then build layout from the
   real runs and fetched opcode variants. Keep the no-proof and disabled-layout
   paths. Give the optional synthesis callback the resulting layout.
3. Move `synth.synth(states, pc, volatile, facts, *, objects=(), dispatch=(),
   tables=(), quiet=False, machine=None, verify=None)`, `certify_call` and
   the frontier iteration into evidence with injected execution and analysis.
   Port `synthdomain`, `synthexplain`, `synthconstant`, `synthcopies`, `synthjoin`,
   `synthmemo` and `banksynth` with their callers. Pass memory bounds as IR
   records. Require the matching machine for mapped synthesis.
4. Move `synth.unproven(song, synthesized)` and `join(song, synthesized)` into
   evidence. Keep the original proof intact. Union executed code, edges and
   loads. Exclude synthetic stores outside certified stored bytes and permitted
   volatile addresses from accesses, slots and bases. Preserve bank-qualified
   exclusions and the existing scratch, fetch and cell merge rules. Retain
   exclusions for diagnostics. Only `outcome == "unreachable"` authorizes
   removing a side. Unresolved paths keep their deoptimization behavior.
5. Preserve `_unproven`, `_only_run`, `_fields` over all candidate bytes and
   overrun store guards. Re-lift when paths, guards, fields or state adjustments
   require it. Check `cgen.__init__`, `cgen.__main__`, `smc/{banked,exercise,outcomes}`
   and callers in `tools/{wplift,cgenplay,liftime}.py` for legacy type checks,
   module strings, serialized inputs and imports.

## Acceptance and dependency removal

Run the following test families against the extracted code. Braces abbreviate
individual source files. Preserve independent expected results and negative
cases. Compare serialized outputs from separate old and new environments.

| Source tests | Required comparison |
| --- | --- |
| awhbitahl `tests/test_{trace,provenance,native_drivers,native_hooks,observe_heights}.py` and `crates/awhbitahl-core/tests/{core,device}.rs` | Ordered events, bank projections, callbacks, cancellation, initial states, heights and exact save/restore |
| awhbitahl `tests/test_{runfacts,planned,answers,banked,banked_inputs,banked_host,facts_union,factsdiff,factsources,fuzz_facts}.py` | Exact call scope, optional maps, all state relations, proof methods, failure types and banked accesses |
| awhbitahl `tests/test_{synth,synth_join,synth_memory,banksynth}.py` | Same frontier decisions, run origins and omitted stores. A synthetic-only write cannot promote a constant to writable storage. |
| darc-cyty `tests/test_{layering,pickle,program,declared,observed,banked,mapped,extents,cells,random,because,display,typed}.py` | Same partitions, reasons, candidate masks, reach, overrun records, field identities and serialization round trips |
| DI `tests/test_{certified,certified_scope,declared,extents,underlay,folds,facts,wholeprog,cgen,pcode2mlir,pointer_walks,polling}.py` | Same guarded paths, traps, code variants and machine-visible effects against Jennings, including both sides of a scope boundary |

Use `facts.diff` and `factsdiff.compare` for added and removed elements and
frontier sides. Use `factsources.Sources` on the producing side of each difference.
Compare remaining fields and scope separately. Element equality cannot detect
missing versus empty relations, changed assumptions or reordered states.

Cut over the Python callers and native bindings together once these checks pass.
Remove legacy requirements, Cargo aliases and lockfile entries, build-image
installs, plugin registrations and compatibility imports. Build clean wheels and
exercise the actual installed CLI. Inspect `python -m pip inspect` and the resolved
Cargo tree including optional adapter features for transitive references to all
three upstreams. Run Cargo through the repository cache wrapper. Check import
direction in each isolated library and test the full DI install without sibling
checkouts on the path. Any remaining transitive dependency blocks retirement.
Keep the reference snapshots and provenance manifest for regression tests.

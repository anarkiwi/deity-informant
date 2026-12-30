# Decompilation evidence

Install the development dependencies for Stoneburner checkpoint encoding.

`deity_informant.cgen.planner.capture` collects a decision checkpoint per
translation in the current context. It also enables the storage inventory.
A checkpoint is an offline record of the evidence and representation choices.
It contains no executable snapshot of the compiler.

```python
import json
from pathlib import Path
from deity_informant.cgen import planner
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases

case = next(c for c in cases() if c.name == "pointer")
with planner.capture() as checkpoints:
    exercise(case)
Path("build/plan.json").write_text(json.dumps(checkpoints[0]))
```

For a real program wrap the existing checked translation in the same context.
Use `capture(explain_addresses=[...])` to retain full darc-cyty object
boundaries and deciding fact keys for particular bytes. Keep private captures
local. Query saved evidence without another optimizer run.

```sh
python -m deity_informant.cgen.planner build/plan.json --address 0x20
python -m deity_informant.cgen.planner build/plan.json --pc 0x1000
python -m deity_informant.cgen.planner build/plan.json --name array0
```

The filters intersect. Each result contains an original instruction and bus
slot, target evidence, supporting byte classifications and the operations that
share its origin. The name filter covers marked emitted accesses and promoted
lvalues. Unmarked expressions remain unresolved. Machine records use canonical
names before optional presentation renames. No slot evidence is inferred from
an emitted name.

## Representation boundary

DI chooses a retained memory operation's target, address interval and device
expression before structuring its function. C construction and the planner
read the same frozen access decisions. The storage plan uses identifiers in
declarations and expressions, the hidden operands of word accessors, and
explicit dependencies of runtime fragments. It checks site coverage and
resolves each state's packed runs, object extents and optional placement
before layout renaming and source printing. Each header uses a separate
memory view.

To capture the inputs to both the machine-specific lowering and the final
printer, use the same translation with `planner.capture(boundary=True)`.
This option includes initializer data and complete program representations.
Keep the resulting fixtures private.

```python
with planner.capture(boundary=True) as checkpoints:
    exercise(case)
checkpoint = checkpoints[0]
Path("build/boundary.json").write_text(json.dumps(checkpoint))
profile = checkpoint["boundary"]["optimizer"]
Path("build/input.mlir").write_text(profile["module"])
print(profile["dialects"], profile["types"], profile["residues"])
```

* `boundary.optimizer` records the exact generic MLIR after the upstream
  optimization pipeline, before DI's LLVM round trip. Operation paths
  encode nested region, block and operation ordinals. Paths survive SSA
  renaming and only identify operations within that module. The other
  stages use function-local ordinals. Match stages through the site ledger.
* `residues` counts occurrences of recognized DI symbols, attributes and
  operations. A matching symbol spelling alone cannot establish its
  meaning. The profile checks structure, arity and recorded metadata.
  Use MLIR's verifier to check operation semantics.
* `boundary.storage_plan` records original references and physical layout.
  The `plan` stage of the checkpoint carries access targets and intervals.
  A missing emission marker remains visible in the decision ledger.
* `boundary.printer` records C syntax trees, runtime sections, header inputs
  and optional line mappings. This private diagnostic format depends on the
  current C node definitions. It carries no live program or proof objects.

```sh
python -m deity_informant.cgen.planner build/boundary.json --replay
```

Replay verifies the checkpoint, reparses the optimizer input, regenerates
the C units and state headers from the printer fixture, and compares their
combined digest. It requires the DI development environment and formatter.

## Portable MLIR

A boundary capture also contains one verified MLIR module for each initial
state in header order. Export by zero-based ordinal. The state label and
SHA-256 digest accompany the module in `boundary.portable`. Older checkpoints
without these modules still support printer replay.

```sh
python -m deity_informant.cgen.planner build/boundary.json --portable 0 > build/state.mlir
mlir-opt build/state.mlir --convert-to-llvm --reconcile-unrealized-casts |
  mlir-translate --mlir-to-llvmir > build/state.ll
```

The exported file is the complete compiler input. DI emits it after signature
pruning and arithmetic recovery, while memory operands still denote byte
addresses. Overlapping access ranges share an initialized global, including
aliases across functions. The lift's address sets and proven hulls bound
indexed accesses. A wide unresolved interval can keep a large backing array.
Instance lookups use immutable typed tables. These modules inherit the original
translation's assumptions about valid entry calls and reachable addresses.

Public entries take two bytes (accumulator and status) and return nothing.
When init was replayed, its zero-argument prologue performs the ordered device
effects once. The globals already contain the post-init memory. A host supplies
the declared external functions it uses, with unsigned C types
`uint8_t io_read(uint16_t)`, `void io_write(uint16_t, uint8_t)` and
`void trap(uint16_t)`. The module implements mixed RAM/device dispatch and
constant-byte checks. Source locations are opaque to downstream compilers.

This is a private execution fixture. The production C path still chooses
record layouts, packing and names, recovers word and cursor expressions,
and uses the existing C printer. The module does not encode those C
presentation decisions or establish a public library API.

## Contract

- `facts` separates certified, synthetic and admitted targets. It preserves
  source IDs, bank context when available, original copy identity and the
  difference between pointer and data slots. A length-limited certificate
  covers only its declared calls. An uncertified translation has no certified
  site obligations.
- `stages` records access origins after direct MLIR optimization, after LLVM,
  after storage partitioning, at the structured C plan and at marked C uses.
  Indices are local to the checkpoint. The origin join uses original PC and
  direction. Multiple bus slots can share the same origin. Links are candidate
  correspondences and cannot on their own prove which slot a folded operation
  implements. A missing marker does not prove dead code.
- `decisions` records one disposition per source access. `storage` keeps the
  per-state logical objects and physical owners. `updates` retains SSA-derived
  state roles, while `io`, `operands`, `scratch` and `variables` preserve
  the corresponding translation evidence.
- `planner.verify(checkpoint)` recomputes links, checks site and object
  uniqueness, writable ownership and the saved digest. The separate output
  digest binds the C and headers. Run the replay harness for semantic checks.

Missing origins, ambiguous links and missing emission markers are diagnostic
results. Do not use them to justify storage promotion or access deletion.

## Representation decisions

Each entry in `views` records an anchor, the indexed store PCs and targets,
the applicable rules, the selected rule and any fallback reason. State and
field names describe the anchor. A common consumer must occur in the dataflow
of every target. A clear or index-copy view describes the participating writes,
without assigning that role to other uses of the backing. A held span may
have no store reaching its own origin. Check the corresponding object's
`mutable` flag before counting it as unidentified mutable state.

Device decisions appear under `stages.plan[].device`. Fixed addresses must
match the model exactly. For an indexed register the selector, sign and bias
must reproduce the original address across the live selector domain and
each target must be a member of the same group. The emitter checks the
resulting C expression before using it. Raw addresses retain a reason.

## Offline rule selection

With development dependencies installed, run

```sh
python -m deity_informant.cgen.policy build/study build/checkpoints/*.plan.json
```

Use a fresh output directory. The study builds a clause of applicable rules
for each indexed store and modeled device occurrence. Stoneburner-MLIR extracts a minimum cover by
charging each shared implementation once. Its fact discovery tool uses
structural predicates to distinguish the observed view decisions and retains
ambiguous examples. These projections describe the checked decisions on
the input programs and do not establish legality for new programs.
Normal translation only constructs the choices for the current program.

Stoneburner compares the minimum set and single-rule removal against the full
set. `result.json` includes counterexample PCs per checkpoint digest and arm.
An original site remains unresolved if any occurrence lacks an enabled rule.
Empty clauses stay unresolved under every arm. This analysis measures
availability of representations. It cannot rank alternate generated binaries
or justify dropping rules solely because they are redundant on one corpus.
Run the replay and performance comparisons separately on held-out programs.

## Derive families from a saved lift

Run `python -m deity_informant.cgen.planner lift.plan.json --templates`.
The result identifies the source checkpoint by digest.

* State components are strongly connected sets of value dependencies
  from `by` and `source`, with incoming and outgoing addresses. Families
  group matching update summaries. Substitute the bindings with
  `templates.instantiate` to recover each member's summary. The generated
  C supplies ordering and control flow.
* Address templates represent certified slot targets as base plus index
  times stride with explicit missing index runs. Fields with equal support
  and displacement below one stride are candidates for a common record.
  Shared selectors and aliasing require separate evidence. Conflicts report
  changes between certified and joined access sets.

## Choosing physical storage

Use `cgen.Output(storage="isolated")` for the default layout. A writable byte
outside the code span can become an independent scalar when all accesses
resolve to that byte and it has no live neighbor. Adjacent pointer bytes
keep a single word load. The `shared` policy keeps external fixed bytes in
their original regions. The `separate` policy also considers neighbors for
promotion, subject to the same address and alias checks. Compact output keeps
contiguous pointer loads under all three policies.

The binding stage supplies named lvalues over retained bytes. Inspect
`info["access_aliases"]` for their physical offsets, `info["state"]["vars"]`
for independent allocations and `info["state"]["external_exclusions"]` for
the reasons bytes stay in a region.

For a measured choice, use `deity_informant.cgen.storage_study.compare`.
Give it a callback that runs `harness.translate_and_replay` with the requested
`storage` policy and distinct output paths. Keep the sources until it returns.
Use one init and a fixed number of `play(0)` calls with the harness entry status.

```python
def replay(storage):
    return harness.translate_and_replay(
        image, entries, volatile, calls, directory / storage,
        init="init", states=states, proof=proof, loaded=loaded, storage=storage,
    )

study = storage_study.compare(replay, image, len(calls) - 1)
output = cgen.Output(storage=study["selected"])
```

The study rejects replay differences. It measures executable section sizes
and alternates the order of fresh timed instances. A policy must preserve
recovery coverage, size and median paired runtime in both timing orders
against shared storage. Among those policies the smallest code wins, with
runtime breaking ties. The measurements apply to the host compiler, target
and workload used for the study. Normal translation runs no benchmark.

## Shared storage decisions

The production planner freezes carried updates before structuring C. It reuses
the same transition records for reporting. Indexed stores belong to one
component when they share a target byte or an original write PC, including
transitive overlap. Each component selects a common supported interpretation
with minimum aggregate preference rank when possible. Otherwise the views
keep local roles. A local clear describes an indexed store, without claiming
that every use of the underlying bytes is a clear.

The checkpoint retains recurrence descriptions and final object names.
Verification checks the selection against the store witnesses and resolves
mutable views to backing bytes per layout. Targets outside a particular
start state's emitted extent supply no evidence for that layout.

## Replay a policy search

Install the development dependencies and build the native tools. Give each
study a fresh output directory.

```sh
python -m deity_informant.cgen.replay_policy build/policy \
  --checkpoints build/checkpoints/*.plan.json
```

Omit the checkpoint argument to use only generated programs. Saved checkpoints
supply necessary coverage constraints. They do not count as new replays.
The search minimizes enabled representation constructors over the observed
vocabulary. Stoneburner-MLIR excludes each combination of disabled rules
that leaves a required site uncovered. For a failed compile, replay or
measurement it excludes only that complete assignment. The budget counts
both kinds of attempts. Exhaustion without a plan exits unsuccessfully.

The reference enables every constructor. Candidate translation runs under
a scoped rule set. DI checks init and every play call, compares executable
bytes, instrumented block visits and storage measurements, and rejects newly
raw device sites, newly unresolved indexed stores and lost update roles.
CPU times are diagnostic. The policy affects selection only and cannot
override the evidence checks for a constructor.

The tool freezes the selected rules and input digests in `development.json`
before evaluating separate routing and transfer programs. `result.json`
includes both measurements and losses per held-out case. A failed holdout
remains a rejection. A successful run leaves the production default unchanged.
Use fresh families for independent confirmation after tuning.

## Region references

Logical views share the same physical bytes, including overlapping views. Each
certified region operation carries its instruction copies, read or write
direction, address interval, bus slot and SSA role through C reduction. A word
keeps both byte origins. An update keeps both the store and the read.

The planner first looks for one storage role across the targets. When bytes have
multiple interpretations, the operation's own SSA sources and uses can justify
a separate view for each role. Absolute addresses retain the region origin so
relocation and 16-bit indexing are unchanged.

Inspect `aliases` for the backing region, offset, address, role and evidence
basis. `region_uses` records the origins independently from the emitted function
trees. Filter on `raw` and group by `rejection` to diagnose unresolved accesses.
Both pipeline and representation searches minimize `raw_region_uses`.
The metric excludes declarations, static initializers and macro definitions.
`info["unbounded"]` separately lists pointer instructions lacking an address
set. All counts describe the certified workload.

## Semantic recovery

The checkpoint and the inventory expose the same `semantic` decisions. The
planner reads the structured C after storage binding and before formatting.
Each row identifies a function, records the available evidence and says
whether the planner recovered the relationship. Rejected candidates include
a reason. The scope is the generated program under its lift assumptions.

| Candidates | Recovered C | Unresolved metric |
| --- | --- | --- |
| High-byte shifts joined with a low byte using at least one identifier | `word_join(lo, hi)` | `fragmented_words` |
| Conditional expressions probing a byte with `data_at` | `cursor_next(object, base, candidate, sentinel, reset)` | `unresolved_cursors` |
| Additive `data_at` addresses, including cursor probes | `sequence_at`, `indexed_at` or a cursor with a known base | `unresolved_table_reads` |

For each of `words`, `cursors` and `tables`, compare the `_considered` and
`_recovered` counts alongside the unresolved metric. These counts describe
syntax candidates. An unmatched shift can be arithmetic, and a conditional
read can serve a purpose other than cursor movement. A cursor can have a
known sentinel and an unknown source table, so the categories overlap.

`word_join` combines the original operands. Each byte read stays on its
original path. Pair evidence can come from known scalar pairs, two arrays
at the same index, adjacent bytes of one array or distinct fields of one
row. The selector must remain stable between the two reads. Once both
loads complete, an ordered pair of locals retains the identity of its
columns until either byte changes. A merge retains only pairs proved on
every incoming edge, including loop entry and back edges. Different paths
may select different rows. When the expression itself establishes a computed word, the planner can emit the join
without proving a pair. `pair_rejection` records why the pair check failed.

For private helpers, the planner traces the two byte arguments together
through copies and direct calls. Every reachable call must supply the same
ordered sources. Each caller proves its own index relationship, so different
calls can select different entries. Forwarding cycles need a concrete
source. Entry points, escaped functions and conflicting callers cannot supply
this proof. A forwarded pair records the source names and keeps the helper's
operands without copying a caller's index into the helper.

When one byte loads inside a helper, its index must trace to the caller's
actual byte argument. The other byte must use that same index in a parallel
array or at the adjacent position. An unaliased scalar index remains usable
until a write or a call with unknown effects. For cast indices, a reaching
assignment must rule out the residue where the second subscript wraps.

For displaced columns, DI subtracts the physical view origin and signed
index displacement from each certified address. Two reads must use the
same byte selector and cover identical sets of at least two selector
values, with disjoint physical targets and no index wrap. The source names
retain the relative column displacement, so branches and callers must
agree on the alignment. The original C subscripts are preserved.

A downstream join of arithmetic bytes can trace back through a loop.
Both halves must derive from a shared arithmetic producer on each incoming
route, including the one that skips the loop. An update must feed the
same pair back. Partial writes and unproved initial values block this
classification.

A returned record can carry two bytes if every return agrees on the same
ordered sources. Copies must select both fields of one invocation. The pair
survives a branch or loop only when every incoming path establishes it.

Fixed word bases can name columns of a table. Each read must stay within
its backing storage, using certified targets where available. The columns
must share an index. Disjoint ranges, disjoint certified target sets or
opposite address parity establish separate columns. Index bounds cover
both supported C integer widths. Offset normalization preserves casts and
their wrap points. Held storage carries the same access evidence as RAM.

An inline pointer join can span relative and absolute views. Both slots
must identify the same instruction sites and adjacent singleton addresses
in one backing allocation. Its source names use offsets in that allocation.

Fixed operands that address the same mutable array share a storage
descriptor across aliases and functions. DI groups accesses by backing
allocation and fixed base. Certified data reads and writes must cover a
contiguous range of at least two bytes within one byte index's reach.
An address claimed by another fixed base disqualifies both groups.
The descriptor records the backing region, byte offset, first index and
length of the certified footprint.

A fixed lookup also needs at least two certified data addresses in one
backing and no competing fixed base. Every target must be nonvolatile
and free of writes in the certified execution. The lookup descriptor
records the first index and the enclosing span length. For a sparse
footprint, `indices` lists exactly the certified offsets from the fixed
base. Gaps remain unclaimed. Lookup identity makes no guarantee of
immutability in other executions.

A paired word plus a fixed displacement retains both the source pair and
the displacement in its identity. A sum of two word reads can identify
a table and a position when both halves of one word are held and the
play loop advances the other pair as a cursor. Their order in the
addition does not affect the recorded identity.

The planner propagates base identities through reaching definitions, copies
and helper arguments to a fixed point. For an additive read it must identify
one base operand unambiguously. A known table yields `sequence_at`. A proven
mutable array yields `state_at`, and a lookup yields `lookup_at`. Certified singleton reads use `cell_at`, writes
with no matching read use `store_at`, and intersecting fixed views use
`shared_at`. These require matching bus targets for each instruction.
Every member of a shared group must pass, and each view retains its own
index set. A registered stream, unique data owner or displaced array
with verified base and index rows yields `object_at`. Other known bases
yield `indexed_at`. All retain the original object, address
arithmetic and byte storage. Cursor probes keep `cursor_next`
regardless of base classification. The accessor preserves the candidate
expression's promotions and evaluates the reset only on a sentinel match.

Diagnostic counts describe subsets of recovered sites. They exclude
unresolved candidates and do not affect policy selection.

* `unpaired_computed_words` counts recovered `words` rows with `computed`
  set to true. Proven pairs have composition `paired` and are excluded.
  `repeated_byte_words` counts a value used twice. `arithmetic_words`
  includes arithmetic feedback into the join. Subscript arithmetic alone
  does not qualify.
* For other joins the planner traces both operands through reaching
  definitions, internal arguments and record returns. A forwarded field
  resolves at its call site only if all terminal returns and forwarding
  edges preserve the same unmodified byte parameter. The `producers`
  record includes both sets of expressions and the calls traversed.
  Missing evidence leaves the join in `unclassified_computed_words`.
* Each additional composition has a corresponding `_words` count.
  `constant_bytes`, `state_bytes` and `indexed_bytes` describe both
  producers, without claiming a shared index. `fixed_low`, `fixed_high`,
  `state_low` and `state_high` identify one constant or state operand.
  `selected_low` and `selected_high` describe alternatives or predicates.
  `added_high` and `shifted_high` require a loaded low byte and a common
  high-byte operation. `loaded_or_updated` covers alternative loads and
  arithmetic producers on the same operand. `packed_bits` records a mask
  or bitwise combination.
* `indexed_accesses_without_table_identity` counts recovered `tables` rows
  with an explicit `kind` of `computed`, `fixed`, `displaced`, `relocated`
  or `page`, including cursor probes.
* `mutable_indexed_accesses` and `lookup_accesses` count sites in that
  second group with state and lookup descriptors respectively.
  `sparse_lookup_accesses` counts the subset with explicit index sets.
  `logical_state_arrays` and `logical_lookup_arrays` count distinct backing
  regions and offsets for each category. `cell_accesses`, `store_accesses`,
  `shared_accesses` and `object_accesses` count their respective storage
  descriptors. Sites without recognized storage contribute
  to `indexed_accesses_without_storage_identity`.

## Standalone C99 emission

Install the `emitc` extra and put LLVM 22's `mlir-opt` on PATH alongside
the usual DI lift tools. For a raw program with one entry, run

```sh
python -m deity_informant.cgen image.bin --org 0x1000 --entry 0x1000:entry \
    --emitc -o entry.c --source-map entry.json
```

The command writes a self-contained implementation, a declaration header and
an optional JSON map from one-based C line numbers to MLIR locations. Use
one initial state per invocation. Link the implementation with the external
I/O and trap functions declared by the module.

For multiple initial states use `cgen.translate_portable` with the same
`Translation` inputs as `cgen.translate`. The result maps each state label
(or `None` for a raw image) to a separate `deity_informant_emitc.Result`.
Compile these alternatives separately as they define the same entry symbols.
Inspect `diagnostics` for compiler decisions such as refining poison values.

For one common implementation and separate initialized headers, call
`cgen.render_portable(program, "lift.h", split=True)` on the program from
`cgen.lift`. The result contains C files by filename, headers by state label
and source maps by code filename. Write the selected header as `lift.h` and
compile all the C files together. The state unit owns the globals and replay
prologue. With `split=False`, the first result is a single string and the
source map uses the key `None`. The renderer rejects states that require
different executable bodies.

To compare the executable module against a fresh boundary checkpoint, use

```sh
python -m deity_informant.cgen.planner build/boundary.json --view-coverage
```

The report lists zero-based indices into the semantic word and table rows.
It checks emitted locations, follows both byte producers through branch and
call edges, and checks table allocations and logical footprints. Role changes
are reported separately from offsets, sparse indices and displaced rows.
Locations identify the originating SSA operation even when the structured
printer duplicates a use.

DI applies the machine model, proof and device information before handing
each initialized MLIR module to the compiler. This path bypasses the C
printer and its word and table recovery, storage layout, split output and
cost reports. Use the default translation for those features.

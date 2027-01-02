# Critical review

A review of DI's design at `ca9e8873` (0.119.1), with the family at the commits
in [overview.md](overview.md#packages). Findings are ranked by consequence:
what a defect of that kind costs, and how much else it blocks.

Every finding gives evidence as `path:line`, says why it matters, and proposes
a remedy with a rough size (S: days, M: one to two weeks, L: more) and what it
unblocks. *Verified* means I read the cited code. *Inferred* means I concluded
it from something else and say from what. Nothing was executed: DI was not
installed in the environment this review ran in.

## Summary

| # | Finding | Class | Size of remedy |
|---|---|---|---|
| F1 | Names are the data model | Names as data | L |
| F2 | Two pipelines, one name; the IR seam is not on the native path | Parallel pipelines; CPU knowledge in generic code | L |
| F3 | Stated invariants without an enforcing test | Correctness property unenforced | M each |
| F4 | Rust and Python pin different versions of the same semantics | Version drift | S |
| F5 | `Module` and `Program` are mutable bags; pass order is implicit | Global state; ordering dependence | M |
| F6 | Heuristics where an analysis should be | Tuned constants, pattern lists | L |
| F7 | Machine and device knowledge in generic code | Responsibility in the wrong place | M |
| F8 | Tests assert spelling | Test quality | M |
| F9 | The same mechanism implemented several times | Duplication | M |
| F10 | Packages and modules hold unrelated things; names collide | Cohesion | S–M |
| F11 | Gaps in the boundary checks | Enforcement | S |
| F12 | Documents contradict the code | Docs | S |
| F13 | Dead code and unused public API | Hygiene | S |

## F1: Names are the data model

**Evidence (verified).** [naming.md](naming.md#where-names-are-data-today)
enumerates 26 sites in DI that build a name by formatting, four uniqueness
schemes in DI and two in emitc, 16 sites in DI and 6 in emitc that read a name
back as a fact, and the consumer sidlifter doing the same. The sharpest
instances:

- `cgen/portable_inventory.py:556`–`:557`: `role = labels.get(key, role)` then
  `weak = role in ("global", "state", "table", "io_data")`. `labels` holds
  device register names from the machine model. A register called `state`
  changes which views get points.
- emitc `flow.py:52`: two storage names ending `_lo` and `_hi` with one stem
  make a word local. A caller's spelling decides a structural property of the
  output.
- `cgen/layout.py:34`: the same suffix test, to place another suffix.
- `cgen/portable_cost.py:50`–`:52`: an op is classified for `info["emission"]`
  by whether its callee's name ends `_io_read`, `_io_write` or `_codechk`.
- `smc/structure.py:19`–`:79`: the scorecard decides "anonymous" by identifier
  shape.
- `docker/di-state.cpp:19`–`:34`: LLVM memory effects from callee name prefixes
  and suffixes.
- [cgen.md](../cgen.md#migration) says "Generated names, formatting, control
  flow and byte-for-byte equality across relocations are outside the API",
  while 165 test lines, the scorecard and the one downstream consumer depend on
  them.

**Why it matters.** A name has four jobs (identifier, fact, score, test
oracle), so none can change alone. A caller cannot choose names. A metric can
be moved by a rename. A new analysis that wants to pass a fact downstream has
only one channel, a string, and the next stage parses it. Each new recovery
(records, cursors, device writes, operands) has added producers and consumers;
this is the mechanism by which the design accreted.

**Remedy.** [naming.md](naming.md): keys and facts on items, one speller,
then a caller-supplied namer. L: touches about 35 producer sites and the
emitc `Semantics` API. Unblocks caller naming, honest metrics (F8), and a
clean interface for the wide-arithmetic redesign.

## F2: Two pipelines, one name

**Evidence (verified).**

- "Portable" names three things: the flat backend
  (`deity_informant/portable.py`), the standalone lowering of the native lift
  (`cgen/portable*.py`, 24 modules), and an API (`translate_portable`). The
  first and second share no code beyond `integer_ops.py` (17 lines).
- The flat backend passes its MLIR straight to emitc
  (`deity_informant/portable_replay.py:78`–`:84`) and imports nothing from
  `llvm_irbridge` or `cgen`. Four of five supported CPUs therefore get no
  optimization, no function recovery, no storage recovery and no names.
- The native pipeline does not use the IR contract. `deity_informant_ir` is
  imported by two DI modules; `deity_informant_6502` by 33 (130 import
  statements). Instruction semantics reach the native lift through a Rust
  crate dependency on the 6502 provider (`Cargo.toml:13`), and discovery
  through `di_analysis::nmos::discovery` (`crates/di-lift/src/lib.rs`).
- 16-bit addresses are literal: `0x10000`, `65536`, `0xFFFF` on 71 lines in 18
  files of `cgen/`; `mlir.WIDTH` maps `index` to 16 (`cgen/mlir.py:123`).

**Why it matters.** The README presents five CPUs. The valuable half of DI
(everything in [mlir-optimization.md](mlir-optimization.md) and
[standalone-lowering.md](standalone-lowering.md)) works for one. The provider
contract was built so that CPU semantics are pluggable, and the pipeline that
would benefit does not go through it. Adding a CPU to the native path today
means a second `crates/di-lift`, not a provider.

**Remedy.** In order: (a) rename to end the ambiguity: `flat*` for the flat
backend, `lowering/` or `standalone/` for `cgen/portable*` (S, mechanical,
unblocks readable discussion of everything else); (b) make the address width
and space a parameter of `Module` and `mlir.Values` (M); (c) decide whether the
flat backend's MLIR is to be fed to the optimizer, which needs function
recovery first, or whether the native lift is to consume `ir.Provider`
effects (L, a design decision for the owner). Without (c) the two pipelines
will keep diverging.

## F3: Stated invariants without an enforcing test

A class of finding: a correctness property written in a document, that code
can violate while every test passes.

### F3.1 Layout: nothing moved, copied, mirrored or split

**Evidence (verified).** The rule is `docs/stack.md:264`–`:267`. On `main`,
strided lanes (`cgen/portable_storage.py:454`), sparse lanes (`:474`),
per-state windows (`:509`), zeroed padding (`cgen/portable.py:78`–`:83`) and
carried objects (`cgen/portable.py:138`) each move, split or alter program
storage; [layout.md](layout.md#where-bytes-are-moved-copied-mirrored-or-split)
lists 19 mechanisms. The replay harness compares the volatile access log only
(`cgen/harness.py:151`–`:160`), so a consistent relocation is invisible to it.
The commit that fixed table placement (`ba0e82f1`) describes outputs in which
"an array could start part way into a table"; those passed every check.
`info["unmirrored"]` (`cgen/inventory.py:192`) reports a related condition and
fails nothing. The tests that exist are unit tests of `placed` and small
assembled programs (`tests/test_portable_storage.py:715`–`:840`), and the same
file tests lanes as a feature (`:437`, `:459`).

**Why it matters.** The rule is the contract a consumer relies on to map C
back to the original memory. A regression is silent by construction.

**Remedy.** The layout round-trip check in flight on 2027-01-02 (branch
`layout-roundtrip`); requirements in
[layout.md](layout.md#requirements-for-the-check). M. Then decide for each of
L1, L2, L6, L7, L9 whether it is removed or the rule is amended; the document
and the code cannot both stay as they are.

### F3.2 One IR revision across the Rust tree

**Evidence (verified).** [architecture.md](../architecture.md#distribution-boundaries):
"Pin identical IR source and revision across the Rust dependency tree. Check
for duplicate IR versions with Cargo's dependency tree." No workflow runs
`cargo tree` or an equivalent (`git grep` over `.github/`, `tools/`, `tests/`).
`tools/manifests.py` checks that `pyproject.toml` and `Cargo.toml` state the
same DI version, not that dependency pins agree. Today all three crates pin IR
`v0.1.0`, so the property holds by coincidence of nobody having bumped one.
See F4 for the property that does not hold.

**Remedy.** A CI step: `cargo tree -d` fails on a duplicate family crate; and
a check that each Rust tag is within the Python requirement's range. S.

### F3.3 Analysis "must not know a CPU or a machine"

**Evidence (verified).** The distribution table in `docs/architecture.md`
says so. `deity-informant-analysis` has an `nmos` extra that imports
`deity_informant_6502` and an `nmos` Rust feature depending on the 6502 crate,
and DI requires `deity-informant-analysis[nmos]`. `tests/test_boundaries.py`
checks only that *providers* import none of `llvm_irbridge`, emitc or DI
(`:86`–`:91`). [stack.md](../stack.md#layers) describes the `nmos` extra
correctly, so the two documents disagree.

**Remedy.** Amend the table (S), or move `nmos` analysis into its own
distribution (L). The test should assert whichever is chosen, for every row of
the table, not one.

### F3.4 Others of the same class

| Stated where | Property | Enforcement found |
|---|---|---|
| `cgen/llvmopt.py:20`–`:23` (comment) | None of the LLVM passes duplicates, merges or reorders the lift's blocks, so each op's location still names its instruction | None that checks the property after the passes; it depends on the pass list and LLVM version. *Inferred* from reading `llvmopt.py` and the test names in `tests/test_llvmopt.py` |
| `cgen/optimizer.py:83`–`:92` | Every fact the interval cache reads is in `Module.FACTS` | None; the list is maintained by hand, and in-place mutation of a dict fact bypasses it |
| [stack.md](../stack.md#synthetic-facts-deity-informant-evidence) | "Synthetic facts shape code … never table extents, song data or header sizes" | None found by searching tests for synthetic together with extents or headers. *Inferred* |
| [stack.md](../stack.md#facts) | "A fact outside a static bound is a lift error, never a residue to accept" | Not located in DI's Python or as an error string in the crates. *Inferred*; it may be enforced in Rust under another wording |
| [stack.md](../stack.md#layers) | DI never produces certificates | `underlay.certify` (`underlay.py:133`) is a thin wrapper over `deity_informant_evidence.runfacts.certify`; the rule holds in substance, and no test states it |
| [cgen.md](../cgen.md#multiple-states-and-files) | "These macros refer to the original storage, including when two views overlap" | Same gap as F3.1 |
| [testing.md](../testing.md#generated-output-identity) | A change preserves generated C | `tools/cgenref.py` and `liftref.py` are manual; no workflow runs them |
| `program.lift` | The layout computed after the first lift is valid for the second | Not asserted ([lifting.md](lifting.md#key-algorithm-two-lifts-around-the-memory-model)). *Inferred* |

Counter-example, for calibration: "DI rejects incompatible code across states"
([cgen.md](../cgen.md#multiple-states-and-files)) *is* enforced, in code
(`cgen/portable_units.py:232`) and by a test
(`tests/test_portable_execution.py:281`).

**Remedy for the class.** Each rule in `docs/stack.md`'s Rules section gets
either a test name beside it or the word "unenforced". S to annotate; the
annotation is the prioritized list of checks to write.

## F4: Rust and Python pin different versions of the same semantics

**Evidence (verified).**

| Dependency | Python (`pyproject.toml`) | Rust (`Cargo.toml:13`–`:14`, `crates/di-lift/Cargo.toml:18`) | Sibling `main` |
|---|---|---|---|
| `deity-informant-6502` | `>=0.2.3,<0.3` | tag `v0.2.1` | 0.2.5 |
| `deity-informant-analysis` | `[nmos]>=0.2.1,<0.3` | tag `v0.2.1` | 0.2.3 |
| `deity-informant-ir` | `>=0.1.4,<0.2` | tag `v0.1.0` | 0.1.5 |

The sibling crates pin each other the same way (analysis pins 6502 `v0.2.1`
and IR `v0.1.0`).

**Why it matters.** One process runs two builds of the NMOS semantics: the
one compiled into `_native` (0.2.1) lifts and is the reference interpreter;
the Python wheel (0.2.3 or later) supplies `isa` tables to `cgen`, the memory
adapter and `underlay`. A semantic fix released between 0.2.1 and 0.2.3
applies to one and not the other. The Python floor was raised to 0.2.3
deliberately; the Rust pin was not. I could not measure the Rust difference
for 6502 and analysis (the tagged commits were absent from local clones); the
IR Rust source differs by 14 insertions and 4 deletions in three files.

**Remedy.** Bump the three tags, and add the check of F3.2 so they cannot
drift again. S. Unblocks trusting that the reference and the tables agree.

## F5: `Module` and `Program` are mutable bags; pass order is implicit

**Evidence (verified).**

- `optimizer.Module.__init__` (`cgen/optimizer.py:101`) assigns about 45
  attributes and declares 7 more by annotation only. `rendering._module`
  assigns about 25 from outside (`cgen/rendering.py:126`–`:176`) and
  `portable.materialize` about 19 more (`cgen/portable.py:705`–`:850`). Later
  code probes with `getattr(sites.mod, "proof", None)`
  (`cgen/portable_units.py:183`, `:185`, `:207`).
- Cache invalidation is by attribute name: `__setattr__` calls `forget()` for
  names in `FACTS` (`cgen/optimizer.py:84`–`:92`).
- `Module.fx(_name)` returns `self` (`:394`), with five call sites.
- `program.Program` is built with five fields and has the rest assigned,
  including `vars(p).update(...)` (`cgen/program.py:383`) and three more fields
  after `lift` returns (`cgen/__init__.py:146`).
- The order of rewrites is the body of `_prepare` and `prune`
  (`cgen/rendering.py:214`, `cgen/optimizer.py:504`), with eleven separately
  defined pass schedules ([mlir-optimization.md](mlir-optimization.md#the-schedules))
  and three unbounded fixpoint loops.
- `cgen/structure.deep` needs a 256 MiB thread stack and recursion limit
  100,000 (`cgen/structure.py:12`).

**Why it matters.** No stage has a declared input or output, so no stage can
be tested, reordered or replaced alone; `tools/lab` exists to find workable
orders by experiment. A stage that reads an attribute before the stage that
sets it has run gets a stale or missing value and nothing says so.

**Remedy.** Split `Module` into immutable stage results: `Lifted` → `Optimized`
→ `Placed` (storage decisions) → `Lowered` (MLIR text per state). Each stage is
a function from the previous record. Start with `Placed`, because the layout
check (F3.1) and naming (F1) both need storage decisions as data. M. Make
value traversal in `func.py` iterative and delete `structure.deep` (S).

## F6: Heuristics where an analysis should be

The owner's standard: tuning a constant or extending a pattern list means the
problem is not understood, and mostly-right is not right.

**Evidence (verified).**

| Site | What | Should be |
|---|---|---|
| `cgen/arithmetic.py:227`–`:256` (`_pairs`) | Scores 3/2/1/0 for candidate byte pairings; highest total wins | A storage-level fact "these cells are one value", established over all uses ([wide-arithmetic.md](wide-arithmetic.md#what-the-heuristic-protects)) |
| `cgen/carries.py:62` | Sums of at most 3 terms | No bound, or a bound derived from the width of the carry |
| `cgen/carries.py:67`–`:160` | Three comparison spellings read as carries | A normal form for comparisons |
| `cgen/regions.py:13`, `cgen/optimizer.py:633`, `:636` | `BOUNDED = 0x200`: an access spanning less is "bounded" | A bound from the access's own evidence; the constant is two pages of a 6502 |
| `cgen/func.py:81`, `:85` | `LOOP_STEPS = 256`, `POINTS = 16`: widening limits | Widening with a justification for each limit, or an exact domain |
| `cgen/portable_storage.py:385`–`:391` (`_compact`) | Byte-cost comparison decides whether a table is split into sparse lanes | Not a cost question: the layout rule forbids the split (F3.1) |
| `cgen/portable_storage.py:454`–`:472` (`lane`) | A strided run, or "a single affine shift" fit with a computed bias | As above |
| `cgen/portable_storage.py:527` | A window is used when `length + 2 <` the span | As above |
| `cgen/portable_words.py:54`–`:105` | Edge-counting profitability rules for carrying a word | Follows from word identity as a fact |
| `cgen/portable_devices.py:175` | Two consecutive writes to a split register | Acceptable as a presentation rule; it is gated by exact slice equality |
| `cgen/portable_records.py` | Stride must be a power of two recognized from a shift by a constant | Stride from the access set |
| `cgen/portable_operands.py:76`–`:103` | Masks `0xF0`/`0x0F` mean `high_bits`/`low_bits` | Bit ranges from the machine model's register fields |
| `cgen/composition.py` | Fifteen-way classification by sets of producer kinds | Reporting only; harmless but unprincipled |
| `smc/structure.py:19`–`:79` | Identifier shape means anonymous | F1 |
| emitc `flow.py:52` | `_lo`/`_hi` | F1 |

**Why it matters.** Each is right on the programs it was tuned on. The
storage ones (`_compact`, `lane`, windows) produced the layout regression of
F3.1. The arithmetic ones are the subject of the peer's redesign.

**Remedy.** Two analyses replace most of the table: storage identity (which
bytes are one object, from the memory model and access sets, with the layout
rule as a hard constraint) and value identity (which bytes are one wider
value). L. The remaining constants (`LOOP_STEPS`, `POINTS`, `BOUNDED`) each
need a written derivation or removal.

## F7: Machine and device knowledge in generic code

**Evidence (verified).**

- `pyproject.toml` describes the package as an "NMOS 6510 toolkit"; the README
  lists five CPUs.
- `cgen/portable_names.py:12`–`:15`: parameter names `a`, `status` keyed by
  MLIR type strings. `cgen/portable_inventory.py`: stack detection by `STACK`,
  `PUSHES`. `underlay.py:15`–`:18`: seven opcode encodings matched by hand.
- `cgen/arithmetic.py:967`: a rewrite whose docstring names a sound chip's
  cutoff register; [arithmetic.md](../arithmetic.md) says "SID cutoff uses
  `n = 3`".
- `smc/playroutine.py:56`, `smc/storage_cases.py:53`, `smc/variations.py:31`:
  synthetic programs store to `$D400`. `smc/selection.py:58` matches the text
  `STA $D4`. `smc/quality.py:38`–`:44` accepts only `init` then `play(0)`.
- `memory_adapter/display.py`, `typed.py`: VIC-II and CIA register decoding in
  the installed package, unused by the lifting path.
- `deity_informant/ay.py`, `sndh.py`: file-format loaders for two other
  machines at the top level of the package.

**Why it matters.** The generic-sounding modules (`cgen`, `smc`, `quality`)
cannot be reused for another machine without editing them, and a reader cannot
tell which parts are general. The scorecard's corpus being one chip's
init/play routines means the heuristics of F6 are tuned on that shape.

**Remedy.** Move machine knowledge behind the machine model
(`retrochipmap`) or into the consumer: register field masks and split
registers (for `portable_operands`, `portable_devices`), the synthetic corpus
and its reducer, the video adapters. M. Depends on F1 for the naming part.

## F8: Tests assert spelling

**Evidence (verified).** 165 lines in `tests/*.py` (27,665 lines, 135 files)
match `assert "<literal>" in` or `not in`. Most in
`tests/test_portable_devices.py` (18), `test_variations.py` (13),
`test_portable_operands.py` (11), `test_llvmopt.py` (9),
`test_portable_execution.py` (8). Examples:
`tests/test_portable_devices.py:136` (`"write_pair_hi_lo(" in result.source`),
`tests/test_portable_names.py:91` (`"uint8_t reg_a_1000 =" in code`),
`tests/test_data_layout.py:68` (`"pitch_less1_lo[" in code`),
`tests/test_arith_idioms.py:432` (`code.count("word_join(") == 4`),
`tests/test_cost.py:99`–`:100` (counts of `"goto "` and `"\n}\n"`).

**Why it matters.** These pass when the spelling is right and the behaviour
wrong (a helper named `write_pair_hi_lo` that writes low first), and fail when
behaviour is right and spelling changed. They are the reason a rename needs a
release, and they give no protection against F3.1.

**Remedy.** Assert on facts: `info["names"]` entries, inventory rows, replayed
bus order. M, after F1 step one provides the facts. The count-of-gotos tests
should use the tree-sitter counters.

## F9: The same mechanism implemented several times

**Evidence (verified).**

| Mechanism | Implementations |
|---|---|
| Lifted P-Code to C | `cgen` + emitc; the flat backend + emitc; `tools/pcode2c.py`; `tools/pcode2mlir.py` + `tools/structure.py` through upstream EmitC |
| "These two bytes are a word" | `cgen/arithmetic.py` `_pairs`; `hide`/`show`; `cgen/portable_words.py`; emitc `flow.py:52`; `cgen/layout.py:34`; sidlifter ([wide-arithmetic.md](wide-arithmetic.md#stages-that-recognize-words)) |
| Unique name generation | Four schemes in DI, two in emitc ([naming.md](naming.md#di-uniqueness-schemes)) |
| Counting control flow in C | `smc/structure.py` (tree-sitter); `tools/cmetrics.py` + `ctree.py` (tree-sitter); `cgen/portable_cost.py:9`–`:18` (line prefixes) |
| MLIR pass schedules | Eleven, in six files ([mlir-optimization.md](mlir-optimization.md#the-schedules)) |
| Port-value transfer function | `underlay.py` by opcode; the general solver in `deity-informant-analysis` |
| Location-string grammar | Written in `emit.py`, `portable_views`, `portable_words`, `portable_cost`; parsed in `mlir.py`, `portable_names`, `portable_pairs`, `portable_cost`, emitc `semantics._tag` |
| Shared tails | `cgen/portable_tails.py`; emitc `tails.py` |

**Why it matters.** Each copy has its own criteria, so they disagree at the
edges, and a fix to one leaves the others.

**Remedy.** One module per mechanism: a location-tag codec (S); one C metrics
library shared by `smc` and `tools` (S); retire `pcode2c`/`structure.py` once
the Frama-C slice test runs on emitc output (M). The word and naming rows are
F6 and F1.

## F10: Packages and modules hold unrelated things; names collide

**Evidence (verified).**

- `smc/` is half SMC scenarios (2,121 lines) and half quality scorecard
  (2,328) plus its corpus generators (464); see [smc.md](smc.md).
  `pyproject.toml` already separates them for dependency checking.
- `smc/asm.py`, an assembler wrapper, is imported by sidlifter from four
  modules and by `tools/`.
- `cgen/structure.py` (26 lines) is a stack-size helper; `smc/structure.py` is
  C metrics; `tools/structure.py` is a structuring tool; IR has
  `structured.py`.
- "records": `deity_informant/records.py` (call records), `cgen/records.py`
  (stride inference for store liveness), `cgen/portable_records.py` (device
  records), emitc `records.py`, memory `records.py`.
- "layout": `cgen/layout.py` (caller names), `call_layout.py`, IR `layout.py`,
  memory layouts, `crates/di-lift/src/layout.rs`.
- "carry": `crates/di-lift/src/carry.rs` is about carried index registers;
  `cgen/carries.py` is about arithmetic carries. "lanes": `lanes.rs` is status
  flag lanes; `portable_storage.Lane` is strided storage.
- `wholeprog.py:21` re-exports the flat backend's `Program` as
  `PortableProgram`.
- `cgen/__main__.py` is imported as a library.

**Remedy.** Split `smc/` into `smc/` and `quality/`; move `asm` up; rename the
colliding modules when they are next touched. S–M, mechanical, and it makes
F7 visible.

### Module size and cohesion

From `python tools/importgraph.py deity_informant` at `ca9e8873`. 107 modules,
22,805 lines, no import cycles.

| Module | Lines | Fan-in | Fan-out | Note |
|---|---|---|---|---|
| `cgen.func` | 1,185 | 7 | 2 | One class, `Func`, with intervals, points, addresses, accesses and copy indices |
| `cgen.arithmetic` | 1,166 | 9 | 1 | Second-highest fan-in: other stages call into word recognition |
| `cgen.portable` | 896 | 1 | 8 | `materialize` is 190 lines |
| `smc.structure` | 858 | 1 | 0 | Independent C metrics library |
| `cgen.portable_storage` | 707 | 3 | 3 | |
| `cgen.optimizer` | 687 | 1 | 9 | |
| `cgen.llvmopt` | 633 | 1 | 1 | |
| `cgen.portable_inventory` | 622 | 3 | 8 | Reporting and the emitc `Semantics` in one module |
| `cgen.emit` | 569 | 7 | 2 | |
| `cgen.program` | 564 | 3 | 7 | |
| `cgen.rendering` | 436 | 1 | 18 | Highest fan-out: the pipeline is assembled here |
| `cgen.mlir` | 184 | 22 | 0 | Highest fan-in |
| `cgen.regions` | 105 | 8 | 1 | |

Largest Rust files: `crates/di-py/src/wholeprog.rs` 1,830 lines (the binding
layer is the largest file of the native code), `crates/di-lift/src/func.rs`
1,494, `jit.rs` 832, `exec.rs` 783, `opt/numbering.rs` 756.

The absence of cycles is real and worth keeping. The shape is a hub
(`rendering`) calling a sequence of stages that communicate through `Module`
(F5), which is why fan-out concentrates in one place and the stages look
independent in the import graph while being coupled through attributes.

## F11: Gaps in the boundary checks

**Evidence (verified).**

- `pylint` runs on `deity_informant/` only (`.github/workflows/ci.yml:93`);
  `tools/` (35 scripts) is formatted but not linted, and is outside coverage.
- `tools/doclinks.py` `files()` globs `docs/*.md`; documents in a subdirectory,
  including these, are not checked.
- `tests/test_boundaries.py` restricts `llvm_irbridge` to `cgen/` and
  providers' imports, and forbids private sibling names. It does not check the
  other rows of the distribution table (F3.3), nor private access *within* DI:
  `cgen/rendering.py:351` calls `portable_inventory._targets`;
  `cgen/program.py:182`, `:337` use `wholeprog._native_or_raise` and
  `wholeprog._observer`.
- emitc is imported inside functions at `cgen/__init__.py:165`,
  `cgen/portable_inventory.py:568`, `cgen/portable_units.py:182`, and at module
  level in `cgen/planner.py:10` and `portable_replay.py:8`. The lazy imports
  serve no boundary: emitc is a core dependency.
- Nothing checks Rust pins against Python requirements (F4).
- No test exists for `tools/importgraph.py`, added with these documents; the
  brief for this work excluded test changes.

**Remedy.** Lint `tools/`; make `doclinks` recurse; extend `test_boundaries`
to the table; a pin check. S each.

## F12: Documents contradict the code

**Evidence (verified).**

| Document | Says | Code |
|---|---|---|
| `docs/architecture.md` (title "DI library migration plan") | "DI 0.102 uses …"; it is the file the README and other docs link as the architecture | DI is 0.119.1; the file is a migration plan and work queue. Its companions name packages that no longer exist (`cloudchaymber`, `awhbitahl`, `darc-cyty`) at revision `8e6dcd4` |
| `docs/architecture.md` distribution table | analysis depends on IR and must not know a CPU; evidence depends on IR | F3.3; evidence's `cpu` extra imports the 6502 provider, analysis and jennings, and DI requires that extra |
| `docs/stack.md:264` | Nothing is moved | F3.1 |
| `cgen/harness.py:2` | `docs/cgen.md`, *Validation* | No such section |
| `cgen/marks.py:7`, `cgen/cost.py` | `docs/cgen.md`, *Translation cost* | No such section |
| `devices.py:1` | `docs/wholeprog.md`, *Devices* | No such heading; the text is under another |
| `wholeprog.py:228` | `extents.md` | No such file |
| `smc/__init__.py` | SMC scenarios | Half the package (F10) |
| `cgen/__init__.py` docstring | "Lift 6502 programs" | Accurate, and contradicts the README's framing of `cgen` as the general C generator |
| `smc/structure.py:11`–`:12`, `:151` | Handles `CGEN_STORAGE`, `CGEN_IO_INIT` header macros | Nothing in DI or emitc emits them; only `tests/test_readability.py:147` supplies them by hand |
| [cgen.md](../cgen.md#migration) | Names are outside the API | F1, F8 |

**Remedy.** Retitle `architecture.md` as the migration record and make
[this directory](README.md) the architecture; fix the five dangling
references; S. A check that every ``docs/x.md, *Section*`` reference in a
docstring resolves would have caught four of them.

## F13: Dead code and unused public API

*Inferred* from `vulture` at 60% confidence and `git grep`, not from coverage.

| Item | Evidence |
|---|---|
| `deity_informant/effects.py` (`Effects`, `independent`, `propagate_writes`) | No reference in the package, `tests/` or `tools/`. sidlifter imports `Effects`. A public module with no test in its own repository |
| `smc/oracle.py:49` `n_unclassified` | No reference |
| `cgen/mlirprofile.py` (153 lines) | Referenced only by `tests/test_mlirprofile.py` |
| `call_layout.py` ("Compatibility exports") | Used by three tests |
| `wholeprog.PortableProgram` | Used by one test file |
| `Module.fx` | Returns `self`; five call sites |
| `wholeprog.grouped` legacy keywords | A second calling convention kept for existing callers (`wholeprog.py:156`); sidlifter is pinned to 0.115.0, so the cost of removing it is known |
| `CGEN_STORAGE` handling in `smc/structure.py` | F12 |

**Remedy.** Delete or move to the consumer. S.

## Roadmap

In priority order. Each step is useful alone.

1. **Rename to end the "portable" ambiguity and split `smc/`** (F2a, F10). S.
   No behaviour change; every later discussion gets cheaper.
2. **Bump the Rust pins and add the pin check** (F4, F3.2). S.
3. **Land the layout round-trip check** (F3.1, in flight), then resolve each
   of L1, L2, L6, L7, L9 against the rule. M.
4. **Extract `Placed`: storage decisions as an immutable record** (F5). M.
   The layout check and naming both read it.
5. **Naming step one: keys and one speller, byte-identical** (F1). L. emitc
   first.
6. **Wide arithmetic as a storage-level fact** (F6; the peer's work), meeting
   naming at `Flow.words`.
7. **Metrics and tests read facts** (F8, F1 consumers). M.
8. **Naming step two: `names=`** with the adversarial namer as the invariant
   test. M.
9. **Annotate every rule in `docs/stack.md` with its enforcing test or
   "unenforced"** (F3.4), and fix the document contradictions (F12). S.
   Can be done at any point; it is listed here because steps 2 and 3 change
   the answers.
10. **Decide the future of the flat backend relative to the native pipeline**
    (F2c). A decision for the owner; nothing above depends on it, and
    everything above makes either choice cheaper.

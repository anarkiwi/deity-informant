# MLIR emission, toolchain and optimization

This covers the native pipeline from lifted P-Code to optimized MLIR: emission
(`cgen/emit.py`), the tool boundary (`cgen/mlir.py`, `llvm-irbridge`,
`di-state`), and the optimizer (`cgen/optimizer.py`, `func.py`, `llvmopt.py`,
`unused.py`, `flags.py`, `arithmetic.py`). Use of the tools is in
[cgen.md](../cgen.md#llvm-tools); schedule experiments are in
[mlir-experiments.md](../mlir-experiments.md).

## Responsibility

| Module | Lines | Owns |
|---|---|---|
| `cgen/emit.py` | 569 | P-Code op dicts to MLIR text: one `func.func` per lifted function, `@M`, register cells as allocas, externs `io_read`, `io_write`, `trap`, `codechk` |
| `cgen/mlir.py` | 184 | Finding the tools (PATH, else the `di-mlir` Docker image), the first `mlir-opt` schedule, and `Op` with decoded locations |
| `cgen/func.py` | 1,185 | `Func`: interval and point analysis of one function's values, addresses and accesses |
| `cgen/optimizer.py` | 687 | `Module`: facts shared by all functions, the order of whole-module rewrites |
| `cgen/llvmopt.py` | 633 | Lowering MLIR to LLVM IR with accesses as calls, running LLVM passes through `di-state`, raising the result back |
| `docker/di-state.cpp` | — | A small LLVM tool that gives those calls memory effects and runs a requested pass list |
| `cgen/unused.py` | 254 | Dropping values nothing observes, across function signatures |
| `cgen/flags.py`, `cgen/arithmetic.py`, `cgen/carries.py` | 187, 1,166, 174 | Flag forms and word arithmetic; see [wide-arithmetic.md](wide-arithmetic.md) |
| `llvm-irbridge` | 1,263 | `Toolchain`, `Pipeline`, `MLIR`, `LLVM`, `Pass`, the generic-form reader and printer |

## Data between stages

| From | To | Form |
|---|---|---|
| `emit.emit` | `mlir.optimize` | MLIR text; every op carries `loc("0xPC"("fi:node"))` |
| `mlir.optimize` | `optimizer.Module` | `llvm_irbridge.ir` tree of `mlir.Op`, each with `pc`, `loc` chain and `view_id` decoded from its location string (`cgen/mlir.py:99`–`:170`) |
| `Module` | `llvmopt.combined` | The same tree, lowered to LLVM IR text |
| `llvmopt.combined` | `Module.load` | Tree again, re-read through `TIDY` |
| `Module` | `portable.materialize` | `Module` object: `funcs` plus about 45 attributes |

Source locations are the only channel that carries instruction identity
through `mlir-opt` and LLVM. `emit.py:75` formats them; `mlir.py:134`–`:170`
(`_sites`, `_instruction`, `_chain`) parse them back by string splitting.
Register identity rides the same channel as a location tag
`register:{slot}:{kind}` (`emit.py:445`), which `portable_names.py:24` parses
later.

## The schedules

Passes run at four levels. The production MLIR and LLVM pipelines are defined in `cgen/schedules.py`.

| # | Where defined | Schedule | Runs |
|---|---|---|---|
| 1 | `crates/di-lift/src/opt/` | constants, numbering, liveness, cleanup, checkpoints | Inside the native lift, on P-Code |
| 2 | `cgen/schedules.py` `OPTIMIZE` | `canonicalize, mem2reg, inline, symbol-dce, canonicalize, cse, sccp, canonicalize, cse` | Once, then again for each round in which a `no_inline` callee is left with one call site (`mlir.py:63`) |
| 3 | `cgen/schedules.py` `LOWER` | `convert-arith-to-llvm, convert-cf-to-llvm, convert-func-to-llvm, convert-ub-to-llvm, reconcile-unrealized-casts, ensure-debug-info-scope-on-llvm-func`, then `mlir-translate --mlir-to-llvmir` | Every `combined` call |
| 4 | `cgen/schedules.py` `MEMORY` | `sccp, correlated-propagation, early-cse<memssa>, gvn (scalar only), dse` | `Module.combine` |
| 5 | `cgen/schedules.py` `OVERWRITTEN` | `early-cse<memssa>, dse` | `Module.simplify` |
| 6 | `cgen/schedules.py` `PASSES` | `instcombine, early-cse, correlated-propagation, sink, constraint-elimination, instcombine` | `Module.simplify`, on functions declared pure |
| 7 | `cgen/schedules.py` `HEADS` | `break-crit-edges, fix-irreducible` | `Module.simplify` |
| 8 | `cgen/schedules.py` `RAISE`, `TIDY` | `mlir-translate --import-llvm`; `canonicalize, cse` | Every `combined` call |
| 9 | `cgen/schedules.py` `UNUSED` | `remove-dead-values, symbol-dce` | `Module.drop_unused`, to a fixpoint |
| 10 | `cgen/schedules.py` `MATERIALIZE` | `canonicalize, cse, symbol-dce` | `materialize`, per start state |
| 11 | `deity-informant-emitc` | verification by `mlir-opt`; then its own tails, outline, induction, lifetime and record rewrites | `emit` |

`tools/lab/` records the compiler calls of a lift and compares alternative
schedules at one of them offline. It exists because the order above was arrived
at by experiment.

## Order of whole-module rewrites

`rendering._prepare` (`cgen/rendering.py:214`) fixes the order:

1. `emit.emit`, `mlir.optimize` (schedule 2).
2. `Module.combine` (`optimizer.py:177`): `forward`, `calls`, per function
   `fold_known_addresses` and `flags.settle`, then `optimize` (schedules 3, 4,
   8).
3. `Module.prune` (`optimizer.py:504`):
   1. `arithmetic.recover` per function;
   2. `simplify`: `arithmetic.hide`, `optimize(pure=…)` (schedules 3, 5, 6, 7,
      8), `arithmetic.show`;
   3. `unwritten`, `calls`, `kfold` per function;
   4. `drop_unused` (schedule 9 in a loop with `uncall` and `forward`);
   5. `unwritten`;
   6. `while unread_stores(): drop_unused(); unwritten()`.

Three of these are fixpoint loops with no stated bound: `mlir.optimize`
(`mlir.py:67`), `drop_unused` (`optimizer.py:462`) and the `unread_stores`
loop (`optimizer.py:518`). Each strictly removes something per round (a
`no_inline` mark, a value, a store), so each terminates; none records how many
rounds it took.

## Key algorithms and their soundness conditions

### Memory accesses as calls

LLVM would treat `@M` as one 64 KiB array and could not see that an access
reaches a device. `llvmopt.lower` (`llvmopt.py:201`) turns every `memref`
access into a call of `@__ld.G` or `@__st.G` and `di-state` gives each callee
its effects. `Module.optimize` (`optimizer.py:189`–`:212`) tags each access:

| Tag | Condition in `optimizer.py` | Effect in `di-state.cpp` |
|---|---|---|
| `.d` | an I/O call whose whole interval is I/O; or a bounded or overrunning store; or an access whose interval meets a volatile address | Not an ordinary memory access: nothing is forwarded across it |
| `.s` | a load whose interval no access of the module writes | Reads immutable memory |
| none | otherwise | Ordinary load or store of the global |

The soundness of every forwarded load and deleted store therefore rests on
`Func.addr_iv` being an over-approximation of each access's addresses, and on
`written` covering every store. Both are computed from the facts on the
`Module`.

The tag is carried in the callee's name. `di-state.cpp:19`–`:34` decides
effects with `Name.starts_with("__ld.")`, `Name.ends_with(".d")`,
`Name.ends_with(".s")`. Load ranges are likewise encoded as a name suffix
`.rLO_HI` (`llvmopt.py:205`). This is an internal encoding, not a public name,
but it is the same design choice as elsewhere: a string carries a fact and the
consumer parses it. See [review.md](review.md#f1-names-are-the-data-model).

### Cache invalidation by attribute name

`Func` caches intervals. `Module.__setattr__` (`optimizer.py:89`–`:92`) calls
`forget()` when an attribute named in `Module.FACTS` (`:84`) is assigned.
Soundness condition: every fact the intervals read is in `FACTS`, and facts are
only ever replaced, never mutated in place. Neither is enforced: `FACTS` lists
19 names by hand, and `self.addr_sets` and `self.sets` are dicts that callers
could update in place without triggering `forget()`.

### Dropping unobserved values

`unused.drop` (`unused.py:32`) marks parameters and results with attributes,
runs `remove-dead-values`, and reads back which survived. It stands in an
opaque op for each I/O read that is made for its value alone, so the pass may
remove it when the value is unused. Soundness condition: `discarded(f, o)` is
true only for reads with no side effect, which `Module.drop_unused` decides
from `mem.sensitive_in` (`optimizer.py:457`). A device whose reads have effects
must therefore be declared sensitive by the caller; nothing infers it.

### Unread stores

`Module.unread_stores` (`optimizer.py:399`) removes a store when no byte it may
write is in `read`: the caller's `live` mask, every load's possible addresses
over all functions, and the constant bytes of the code span. With a proof, a
load reads what the certified runs read there (`run_reads`), not its interval.
Soundness condition with a proof: the load is guarded so that an address
outside the certified set deopts. *Inferred* from the guard placement
described in [certified.md](../certified.md#consumers); I did not trace each
guard.

### The 0x200 bound

`Module.extent` (`optimizer.py:612`–`:636`) treats an access as bounded when
its span is under `regions.BOUNDED = 0x200` (`cgen/regions.py:13`). This is a
tuned constant deciding whether an access set is kept as a set or widened.
[review.md](review.md#f6-heuristics-where-an-analysis-should-be) lists it with
the others.

## Invariants

- After `mlir.optimize` no `memref.alloca` remains; otherwise it raises
  (`mlir.py:70`). Every register cell must be promotable.
- Functions are named `f{j}`; entries and private functions are distinguished
  by `Func.private`.
- `mlir.WIDTH` (`mlir.py:123`) maps `index` and `i64` to 16 bits: an `index` is
  an address and addresses are 16 bits. `llvmopt.INDEX = "i64"` (`:70`) is only
  the LLVM lowering of `index`.
- LLVM passes that duplicate, merge or reorder blocks are excluded by choice of
  pass (comment at `llvmopt.py:20`–`:23`), because the location of each op must
  still name its instruction afterwards. This is a property of the chosen
  passes in LLVM 22, not something the code checks.

## Extension points

- `mlir.runner(tools=…)` and the `tools` argument of `render` accept another
  toolchain.
- `llvm_irbridge.record` plus `llvmopt.TRACE` capture every pass's input and
  timing for `tools/lab`.
- A new pass means editing one of the tuples above. There is no registry and no
  declared pre- or post-condition per schedule.

## Known limits

- LLVM 22 only (`mlir.IMAGE = "di-mlir:llvm22-reader"`).
- The optimizer round-trips text: MLIR text to tree to LLVM IR text to tree,
  up to three times per lift plus once per `drop_unused` round.
- `Module` is constructed with `top` and `mem` and then has about 25
  attributes assigned by `rendering._module` and about 19 more by
  `portable.materialize`. Seven are declared by annotation only in
  `__init__` and have no value until some later stage assigns them.
- `Module.fx(_name)` returns `self` (`optimizer.py:394`): a leftover of a
  design in which facts were per lift.
- `cgen/structure.deep` runs rendering on a thread with a 256 MiB stack and a
  recursion limit of 100,000 (`cgen/structure.py:12`), because SSA traversal in
  `func.py` recurses once per value.

## Offline optimizer checks

Use `cgen.mlirprofile.capture(text).plain()` to store generic MLIR with
structural operation identities, source locations and dialect counts.
`mlirprofile.verify(record)` reparses the module and detects changes to the
saved evidence. This lets an offline reader verify a saved optimizer result
without rerunning the lift. `test_optimizer` and `test_tampered_operation`
exercise this API.

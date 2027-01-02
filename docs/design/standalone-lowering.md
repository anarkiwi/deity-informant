# Standalone lowering

The standalone lowering is the 24 modules `deity_informant/cgen/portable*.py`
(5,794 lines) plus `layout.py`, `inventory.py`, `relocations.py`, `units.py`
and `composition.py`. It turns the optimized `Module` into executable standard
MLIR with initialized storage, splits it into compile units, and hands each to
`deity_informant_emitc.emit` with a `Semantics` describing what to call things.

Reference material that this does not repeat:
[cgen.md](../cgen.md) (use, multiple states, external data names),
[portable-inventory.md](../portable-inventory.md) (the `info["inventory"]`
report), [planner.md](../planner.md) (inspecting the MLIR handed over).

## Responsibility by module

| Concern | Modules | Owns |
|---|---|---|
| Storage | `portable.py` (896), `portable_storage.py` (707), `portable_arrays.py` (99), `portable_tables.py` (65) | Which bytes form one C object, its size, whether it is writable, compact lanes, per-state windows, lookup tables |
| Layout | `layout.py` (143) | Caller-supplied table names and origins, bound onto storage |
| Views | `portable_views.py` (117), `portable_calls.py` (23) | Helper functions for indexed access and byte joins (`word_join`) |
| Words | `portable_words.py` (327), `portable_pairs.py` (142), `portable_masked.py` (109), `portable_origins.py` (136), `composition.py` (37), `portable_shifts.py` (199) | Carrying low/high pairs as one `i16`, and shift loops; see [wide-arithmetic.md](wide-arithmetic.md) |
| Records | `portable_records.py` (164), `portable_selectors.py` (135), `portable_fields.py` (144) | Co-indexed device-facing records, selector-to-index recovery, bit-field equivalence |
| Devices | `portable_devices.py` (442), `portable_tails.py` (131) | Ordered two-byte register writes as helper functions, shared terminal write sequences |
| Names and roles | `portable_names.py` (89), `portable_operands.py` (194), `portable_roles.py` (218), `portable_preserved.py` (67), `portable_cursors.py` (383) | Parameter and local hints, operand descriptions, storage roles, sequence cursors |
| Inventory | `portable_inventory.py` (622), `inventory.py` (257) | The physical storage report and the `Semantics` passed to emitc |
| Units | `portable_units.py` (268), `units.py` (14), `relocations.py` (76), `portable_cost.py` (117) | Partition by linkage, relocation of address operands, site and cost records |

## Inputs and outputs

| Function | Input | Output |
|---|---|---|
| `portable.materialize(mod, states, prologue, *, stable, layout, preserve_loads)` (`cgen/portable.py:705`) | `optimizer.Module`; `states` as `(label, image, io rows)`; optional `layout.Layout` | `[{"state", "module", "sha256"}]`, and about 19 attributes assigned onto `mod` |
| `portable_inventory.semantics(mod, program, layout)` (`portable_inventory.py:566`) | `Module`, `Program` | `deity_informant_emitc.Semantics` |
| `portable_units.compile_units(modules, entries, init, header, split, sites, …)` (`portable_units.py:166`) | Per-state modules | `(files, headers, maps)`: C text by file name, header text by state, source maps |
| `inventory.report`, `portable_inventory.report` | `Module`, emitted locations | `info["inventory"]` |

`Storage` (`cgen/portable.py:49`) is the central record: `name`, `low`, `high`
(inclusive machine addresses), `writable`, optional `lane` (a strided or sparse
projection), and `origins`/`origin` for per-state windows. Every surviving
memory operation maps to one `Storage` in `mod.storage`.

## Key algorithms and soundness conditions

### Storage components

`portable_storage.components` (`portable_storage.py:260`) joins accesses into
one object if and only if their address intervals overlap, transitively.
Adjacent runs stay separate. `placed` (`:328`) then keeps layout tables where
the program has them.

Soundness condition: each operation's interval in `mod.intervals` contains
every address the operation can reach in the emitted C. That holds because the
access is either proven (a certified access set with a deopt guard outside it)
or bounded by `Func.addr_iv`. An access with neither is reported by
`portable_storage.unknown_access` (`:163`) and surfaces as
`info["unknown_access"]`; the lowering does not refuse it.

Consequence for layout: two objects the program treats as separate but reads
with one overrunning index become one object. Whether the objects of the C
match the program's own data structures is therefore a property of access
precision, not of this stage.

### Compact lanes

`portable_storage.lane` (`:454`) and `sparse` (`:474`) store only the bytes an
object's accesses reach: a strided field becomes a dense array indexed by rank,
isolated points are compressed by an injective low-bit projection. Soundness
condition: certified access points are exact (`certified_points`, `:234`,
omits unproven targets), and every access to the object is rewritten to the
same projection.

This changes the data layout of the output relative to the input program.
PR #812 (branch `original-layout`, open on 2027-01-02) narrows it: interleaved
records stay at their original addresses, and `info["strides"]` and
`info["indices"]` then cover only the remaining per-field arrays. That work is
in flight; the description above is `main`.

### Per-state windows

`portable_storage.windows` (`:509`) finds immutable RAM that differs between
start states only by position, and emits one array type with a per-state
origin constant (`Storage.origins`, `{name}_base`, `cgen/portable.py:785`).

### One code body for all states

`materialize` builds `functions` and helper bodies once and emits a module per
state that differs only in declarations and the prologue (`cgen/portable.py:870`–
`:895`). `compile_units` then checks it: the body of every state must have the
same keys and the same `_body_key`, else
`ValueError("initial state changes executable code")`
(`portable_units.py:232`). This is a real invariant, checked at run time.

A side effect is the `defer`/`_freeze` dance (`cgen/portable.py:856`–`:893`):
read-only globals are emitted without `constant` so `mlir-opt` cannot fold a
state's initializer into code, then marked `constant` again by rewriting the
text.

### Words across block arguments

`portable_words.carry` (`portable_words.py`, called at `portable_units.py:66`)
promotes a low/high pair of `i8` block arguments to one `i16`. See
[wide-arithmetic.md](wide-arithmetic.md#standalone-lowering).

### Ordered device writes

`portable_devices._writes` (`portable_devices.py:175`) matches two consecutive
writes to complementary parts of one logical register and outlines them as
`write_{stem}{suffix}_{order}` (`:344`). Soundness: the outlined body is a
clone of the matched slice with its pure dependencies (`_body`, `:231`), and
`_key` (`:268`) compares slices by typed def-use order, so two sites share a
helper only when their slices are identical. The recognition itself is a
pattern: two writes, adjacent, to a register the machine profile describes as
split.

### Roles

`portable_roles.classify` (`portable_roles.py:69`) solves reverse data flow
over block arguments from each storage byte to terminal uses, and `movements`
(`:186`) classifies how each store changes its cell (`flip`, `step`, `rate`,
`replace`). The outputs are strings from a fixed set (`predicate`, `selector`,
`store_data`, `io_data`, `counter`, `cursor`, `latch`, …). These strings are
then concatenated into names; see [naming.md](naming.md#where-names-are-data-today).

## How names reach the C

Nothing in this subsystem has a naming step. Names are produced wherever an
object is created:

| Object | Named at | Form |
|---|---|---|
| Storage | `cgen/portable.py:120` | `memory_{n}` when `stable`, else `data_{lo:04x}` |
| Carried RAM | `cgen/portable.py:151` | `carried_{low:04x}` |
| Window origin | `cgen/portable.py:785` | `{storage}_base` |
| Volatile readers | `cgen/portable.py:816` | `read_bus_window`, `read_volatile_window` |
| Access helpers | `cgen/portable.py:834` | `{storage}_{callee}`: `_io_read`, `_io_write`, `_codechk`, `_load`, `_store` |
| Join helper | `portable_views.py:71` | `word_join` |
| Indexed helpers | `portable_views.py:99` | `read_{storage}_at`, `store_{storage}_at` |
| Lookup tables | `portable_tables.py:15` | `lookup_{i}` |
| Shift helpers | `portable_shifts.py:172` | `shift_{direction}_{mode}{width}` |
| Shared tails | `portable_tails.py:122` | `tail_{pc:04x}` |
| Device writes | `portable_devices.py:344` | `write_{stem}{_from_state,_io_only,}_{hi_lo,lo_hi}` |
| Records | `portable_records.py:121`, `:113` | `records_{low:04x}`, fields `byte_{i}` |
| Views | `portable_inventory.py:563`, `:601`, `:610` | `{role}_{addr:04x}` |
| Register locals | `portable_names.py:55`, `:20` | `reg_{a,x,y}_{pc}`, `scratch_{slot:04x}` |
| Operand locals | `portable_operands.py:73`–`:103` | `{name}_delta`, `_base`, `_input`, `_bits`, joined with `_or_` |
| Layout tables | `layout.py:33` | caller's name, plus `_at{k}` or `_less{k}` |

Each site also does its own collision handling. [naming.md](naming.md)
enumerates these and the code that reads names back.

## Invariants

- Every state module has identical executable code (checked, above).
- `mod.storage` maps each memory op (by object identity) to exactly one
  `Storage`; `view_id` (assigned at `cgen/portable.py:709`) is the op's identity in
  reports.
- A `Storage` with a `lane` is never reached by a `func.call` access
  (`cgen/portable.py:125`).
- Three symbols are reserved when a layout is bound: `mlir_state`,
  `io_bus_read`, `io_bus_write` (`layout.py:111`).
- `relocatable = proof is None` (`portable_units.py:183`): without certified
  facts the output keeps address operands relocatable and skips tails,
  scalarization and state grouping. The uncertified and certified lowerings
  are different products behind one flag.

## Extension points

- `layout=` on `translate`/`render`: a `layout.Layout` of named tables
  ([cgen.md](../cgen.md#external-data-names)). This is the only way a caller
  influences names today.
- `stable=True` selects ordinal storage names that do not change when an
  address moves.
- `Options` passed to emitc (`portable_units.py:189`) are derived from
  `proof`, `split`, `compact`, `outline`, `preserve_loads`; callers cannot
  pass emitc options directly.

## Known limits

- The subsystem communicates through attributes set on `Module`:
  `discards`, `scalar_accesses`, `slices`, `table_accesses`, `padding`,
  `windows`, `window_origins`, `storage`, `intervals`, `mixed`,
  `backing_intervals`, `carried`, `allocations`, `group_state`, `strides`,
  `indices`, `fields`, `scalars`, `smc_operands`, `volatile_readers`,
  `helper_parameters` (all assigned in `cgen/portable.py:705`–`:850`). Later
  modules read them with `getattr(sites.mod, "proof", None)`-style access
  (`portable_units.py:183`, `:185`, `:207`).
- `materialize` is one 190-line function that both decides storage and prints
  MLIR.
- Location strings carry view identity into emitc: `"tables:N"`, `"words:N"`,
  `"site:…"`, `"lane"`, `"field_index"`, `"register:N:kind"`. They are written
  by `portable_views.located`, `portable_words`, `portable_cost` and
  `emit.py`, and parsed by `portable_pairs.py:7`, `:59`, `portable_names.py:36`–
  `:55`, `portable_cost.py:69` and emitc `semantics._tag`.
- `rendering.py:351` calls `portable_inventory._targets`, a private function,
  from another module.

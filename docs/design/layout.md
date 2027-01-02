# Storage placement and the layout round trip

This document describes where the bytes of the original program end up in the
generated C on `main` at `ca9e8873`, every mechanism that moves, copies,
mirrors or splits them or could, and what a check of the layout has to
establish on each target.

A check is being implemented on branch `layout-roundtrip`. It was in flight on
2027-01-02 and is described [below](#the-in-flight-check) as a design under
way, not as something `main` has.

## The rule

[stack.md](../stack.md#lifting-deity-informant) states it (`docs/stack.md:264`–`:267`):

> Tables and variables stay where the program has them. A flat allocation
> covers the whole of every table its accesses touch, with the variables
> between them at their original offsets, and each name is an alias of its
> place there. An access past a table's end is a run-time condition: it reaches
> whatever follows, and nothing is copied or mirrored for it.

and for the memory library (`docs/stack.md:249`): "Tables are declared at their
true extents, in the original memory order."

Restated as a property of the output: there is a map from every original
address that holds data to one C byte, such that adjacent original bytes of one
object are adjacent C bytes, no original byte has two C bytes, and every C name
for data is an expression into that one byte. Nothing is moved, copied,
mirrored or split.

## Why output equality does not enforce it

`harness.replay` compares the ordered log of volatile accesses with the
reference's and the trap result (`cgen/harness.py:151`–`:160`, `_wanted`,
`_same`). It does not compare RAM: the C's storage is private arrays with no
address, so there is nothing to compare byte for byte. A translation that
splits a table into two arrays and rewrites every access consistently produces
identical device writes.

That is what happened. The commit that introduced the current placement
(`ba0e82f1`, 0.119.0) says of the behaviour before it: "Storage was grouped by
the bytes the runs reached, so an array could start part way into a table, and
variables inside its span were moved into arrays of their own." Every replay
check passed on those outputs. The coordinator's brief attributes the
regression to 0.115.0; I did not bisect it.

`wholeprog.check` does compare all of RAM (`wholeprog.py:322`–`:324`), but at
the P-Code level, before any storage decision.

## Placement today: native pipeline

Placement is decided in `portable.materialize` (`cgen/portable.py:705`) from
per-operation address intervals. The steps, in order:

| Step | Function | Effect on placement |
|---|---|---|
| 1 | `_intervals` → `mod.intervals` | Each surviving memory op gets half-open address runs |
| 2 | `portable_storage.partition_operands` (`portable_storage.py:184`) | Self-modified operand cells reached by a wider access are split out of that access's runs; the access becomes a dispatch over several objects |
| 3 | `portable_storage.components` (`:260`) | Union overlapping runs into groups; classify each as scalar, lane, or dense |
| 4 | `_hulls`, `_compact` (`:351`, `:370`) | For dense groups whose hulls overlap: either one object over the hull, or split into dense parts plus sparse lanes, chosen by a byte cost (`:385`–`:391`) |
| 5 | `portable_storage.tables`, `placed` (`:308`, `:328`) | Flat groups that touch a layout table are merged into one object covering the whole table cluster |
| 6 | `_storage` (`cgen/portable.py:111`) | One `Storage(name, low, high, writable, lane)` per row |
| 7 | `_coalesce`, `contained` (`cgen/portable.py:158`, `portable_storage.py:605`) | Row indexing continued across neighbours; a read-only lane inside a dense read-only object is redirected to that object |
| 8 | `windows` (`portable_storage.py:509`) | Read-only objects that differ between start states get a per-state origin |
| 9 | `padding` (`:593`) | Bytes of an object no access reaches are zeroed in its initializer |
| 10 | `layout.bind` (`cgen/layout.py`) | Caller's table names bound as views |
| 11 | `_carried` (`cgen/portable.py:138`) | Live RAM with no remaining access exported as extra read-only objects |
| 12 | `Storage.declaration` (`cgen/portable.py:71`) | Initializer bytes taken from the start image |

The result per object is an MLIR global `memref<Nxi8>` with `low`, `high`
recorded in `mod.allocations` and reported as `info["memory"]`.

### What conforms

- A **dense object** (`lane is None`, no `origins`): C byte `i` is original
  address `low + i`. Step 5 makes a dense object cover every table it touches,
  so variables between tables sit at their original offsets
  (`tests/test_portable_storage.py:715`, `:823`).
- **Names as aliases**: views from `layout.bind` and `portable_inventory._views`
  are macros or expressions into the object
  ([cgen.md](../cgen.md#multiple-states-and-files): "These macros refer to the
  original storage, including when two views overlap").

### Where bytes are moved, copied, mirrored or split

Each row is a mechanism on `main`. "Violates" means the output can differ from
the rule as stated; whether a given program triggers it depends on its
accesses.

| # | Mechanism | Where | What happens | Against the rule |
|---|---|---|---|---|
| L1 | Strided lane | `portable_storage.lane` (`:454`); `Lane.rank` (`:405`) | A field reached at `low, low+step, …` becomes a dense array of `count` bytes indexed by rank | **Split and moved**: the table's other columns are separate objects or absent; adjacency is lost. PR #812 keeps interleaved records in place for the record case; other lanes remain |
| L2 | Sparse lane | `portable_storage.sparse` (`:474`), chosen in `_compact` (`:370`) | Isolated points packed by a low-bit projection with a lookup table and optional page directory | **Moved**, plus new data (`lookup`, `pages`) that exists nowhere in the program. Chosen by a cost comparison |
| L3 | Component split | `components` (`:260`): "Adjacent runs remain independent" | Two runs that touch but do not overlap, outside any layout table, are two objects | **Split** when the two runs are one program object that no layout table covers |
| L4 | No layout without proof | `tables` (`:315`): `mod.extents is None` → `[]` | Uncertified lifts have no table extents; only L3 applies | **Split** possible for any table |
| L5 | Operand cells | `partition_operands` (`:184`); `placed` (`:341`, `code`) | A patched instruction operand is its own scalar object; an access that reaches it and data is dispatched to both | By design ("a patched operand stays with its code"), but the code around it is not data in C, so the operand is an isolated byte. See [requirements](#self-modifying-code) |
| L6 | Per-state windows | `windows` (`:509`); `Storage.origins`, `{name}_base` (`cgen/portable.py:785`) | A read-only table at different addresses in different start states becomes one array type, a different slice of the image per state, plus an origin constant | **Moved** relative to its neighbours; size is the longest window, shorter ones zero-padded (`cgen/portable.py:77`, `ljust`) |
| L7 | Padding | `padding` (`:593`); `Storage.declaration` (`cgen/portable.py:78`–`:83`) | Unreached bytes inside an object are written as zero in the initializer | **Start image differs** from the original at those bytes |
| L8 | Containment | `contained` (`:605`) | A read-only lane inside a dense read-only object is served by the dense object | Conforms (removes a copy) |
| L9 | Carried RAM | `_carried` (`cgen/portable.py:138`) | Live bytes with no access become extra `carried_XXXX` objects | **Split** from their neighbours |
| L10 | Scratch promotion | `cgen/scratch.py:19`; rule in [stack.md](../stack.md#lifting-deity-informant) | Bytes every path writes before reading live in SSA only | Allowed omission ("promoted"); the byte has no place in C |
| L11 | Constant folding | `Module.unwritten` (`cgen/optimizer.py:662`), LLVM `.s` loads | A byte no store writes is read as its value; the load disappears | Allowed omission ("folded") when no access remains; a **copy** in effect when some accesses are folded and others read the array |
| L12 | Unread stores | `Module.unread_stores` (`optimizer.py:399`) | A store nothing reads back is dropped | The running image diverges from the reference at that byte ("dead") |
| L13 | Relocation pools | `relocations.separate` (`cgen/relocations.py:20`) | Without a proof, constant operands are loaded from new `i8`/`i16`/`index` tables | New data; not a copy of program storage, but the object file has data symbols with no original address |
| L14 | Lookup tables | `portable_tables.Tables` (`portable_tables.py:8`) | Instance-dependent constants become `lookup_{i}` tables | New data, as L13; element types may be `i16` |
| L15 | State struct | emitc `Options.group_state` (`compiler.py:207`); `portable_inventory._state` (`:227`) | Writable public objects become members of `struct mlir_state` in declaration order | Each object intact; **order between objects** is declaration order, not address order |
| L16 | Scalarization | emitc `Options.scalarize` (`compiler.py:191`) | A one-byte global becomes a scalar, not `uint8_t[1]` | Conforms for the byte; `&x + 1` is no longer its neighbour |
| L17 | Records | `portable_records.py`; emitc `records.declare` (`records.py:7`) | An object with a power-of-two stride is declared as an array of `struct { uint8_t f0, f1, …; }` | Conforms if and only if the struct has no padding; emitc emits a compile-time size check (`records.py:14`–`:16`) |
| L18 | Mixed dispatch | `cgen/portable.py:823`–`:839`, `_dispatch` | An access that may reach a device or RAM, or several objects, calls a helper that selects by address | Conforms when every RAM arm is an alias; it is where an address the objects do not cover silently goes nowhere |
| L19 | Word promotion | `portable_words.py` | A low/high pair travels as one `i16` in SSA | Conforms: storage is untouched. Listed because a future wide treatment could change it; see [wide-arithmetic.md](wide-arithmetic.md#requirements-for-a-sound-treatment) |

### Reports that touch placement

| Key | Source | Says |
|---|---|---|
| `info["memory"]` | `mod.allocations` | `{name: (low, high)}` per object |
| `info["strides"]`, `info["indices"]` | `cgen/portable.py:805`–`:806` | Step, or explicit points, of each lane (L1, L2) |
| `info["windows"]`, `info["window_origins"]` | `cgen/portable.py:780`–`:793` | Per-state ranges (L6) |
| `info["padding"]` | `cgen/portable.py:773` | Zeroed ranges (L7) |
| `info["slices"]`, `info["table_accesses"]` | `cgen/portable.py:736`–`:767` | Per-view base and runs |
| `info["unmirrored"]` | `inventory.unmirrored` (`cgen/inventory.py:192`) | PCs of stores that reach an address served by more than one object |
| `info["unknown_access"]`, `info["unbounded"]`, `info["overruns"]` | `portable_storage.unknown_access`, `Module` | Accesses without a bound; overrunning stores |
| `info["inventory"]["layouts"]` | `portable_inventory.report` | Physical layout per state |

`info["unmirrored"]` is the existing detector closest to the rule. It marks an
address as conflicted when two differently named objects both have an access
interval covering it, and lists the stores that reach such an address. It is a
report: nothing fails when it is non-empty, and the scorecard treats it as a
count to minimize (`smc/scorecard.py:136`). Its name records the earlier
design, in which a byte served by two objects was kept consistent by mirroring
stores.

### Mirrors in deity-informant-memory

`deity_informant_memory.cells` computes `Cells.mirrors` and `unmirrorable`
(`deity_informant_memory/cells.py:23`, `:55`–`:63`, `:342`): for a store
through one view of a byte, the other views that must see it. DI calls
`cells.cells` once, in `program._fields` (`cgen/program.py:427`), and reads
only `structs` and `scalars` from the result. `mirrors` and `unmirrorable`
have no reader in DI. They describe a storage model (separate objects kept in
step) that the rule forbids; they remain in the memory library's output and
its `because` explanations.

## Placement today: flat backend

The flat backend has one array. `portable_mlir.emit` declares
`memref.global @ram : memref<{size}xi8> = dense<0>` and `@regs`
(`portable_mlir.py:401`–`:402`); C byte `i` of `ram` is address `i`.
`portable_replay._Native.run` copies the image in with `memmove` before each
run and reads all of it back (`portable_replay.py`, `run`). Data accesses past
`size` or in a volatile range go to `port_read`/`port_write`.

The rule holds trivially: identity map, no names, no objects. The flat backend
differs from the native pipeline in one respect that a check must handle: the
image is loaded at run time, not compiled in, so the object file's `ram` is
all zero and the start-image check reads the loader's input instead.

## Requirements for the check

These are requirements on a layout round-trip check for any target, derived
from the mechanisms above. They are not its design.

### Address identity

An address is `(space, bank, address)`, not an integer.

- On a banked machine one CPU address is several places: the device, the RAM
  below it ([adapters.md](adapters.md#underlay)), a ROM. `underlay.below`
  already decides the space per instruction; the place of a C byte has to
  carry the same space.
- Address width is the provider's `address_bits` (8 to 24 today); the native
  pipeline's `np.zeros(0x10000)` masks and `owner = np.zeros(65536)` in
  `inventory.unmirrored` (`cgen/inventory.py:197`) are 16-bit only.
- The Z-machine's story memory, a 68000's 24-bit bus and a Z80's port space are
  different spaces with different widths in one program.

### Completeness

Every data symbol of the object file is accounted for: it is either a place
(with an original address) or declared as having none. Taking the list from
the object file, not from `info`, is what makes the check independent of the
generator's own bookkeeping. Symbols with no address on `main`: relocation
pools (L13), lookup tables (L14), lane lookup and page tables (L2), window
origins (L6), emitc's result structs and statics.

Conversely every original data byte is accounted for: it has a place, or an
omission reason from a closed list, each verified against the reference run
and not taken from the generator's word:

| Reason | Mechanism above | What the reference run must show |
|---|---|---|
| code | — | The byte is fetched as an instruction and never read or written as data |
| untouched | — | No instruction reads or writes it |
| folded | L11 | Every read of it returns the start-image value and nothing writes it |
| promoted | L10 | Every path writes it before reading it within one call |
| dead | L12 | It is written and never read |
| device | — | The address is volatile in that space |

A byte that is padded (L7) and later read, or carried (L9), or reached only by
an overrun, must land in one of these or have a place.

### Start image and running image

- **Start**: each place's C byte equals the original image byte at its
  address, for every start state. This catches L7 and the `ljust` of L6.
- **Lockstep**: after each call, each place's C byte equals the reference's
  RAM byte. This is the RAM comparison `harness.replay` cannot make today. It
  catches a store routed to the wrong object (L18), and a copy that went stale
  (L11 partially folded).
- Bytes omitted as promoted or dead are exempt from lockstep by their reason,
  which is why the reason must be verified.

### Placement

- **Alias, not copy**: no original address has two places. This is the
  invariant `info["unmirrored"]` approximates from intervals.
- **Adjacency**: two adjacent original bytes with places are adjacent in C,
  unless instruction bytes lie between them or they are in different spaces.
  This catches L1, L2, L3, L6, L9, and L15 across objects. Whether adjacency
  across two distinct program objects is required (L15) is a decision for the
  check's owner; the rule's text ("variables between them at their original
  offsets") says it is within a flat allocation.
- **Stride**: a place row with `count` and `stride` covers records and any
  array whose elements are wider than a byte.

### Self-modifying code

Instruction bytes are code, so normally omitted. A patched operand is data the
program writes and the CPU fetches. On `main` it is an isolated scalar (L5)
and the generated code reads it where the instruction would fetch it. For the
check: the operand has a place; its neighbours are code (an allowed adjacency
break); its lockstep value is the reference's byte at that address; and a
patched opcode, which the lift handles by guarded variants and not as data,
has reason "code" only if the reference shows every fetched value was one the
lift holds.

### Elements wider than a byte

An `i16` element in C has host byte order. A place table of byte pointers into
such an object is only meaningful if the generator fixes which byte is low.
On `main` this arises for data the program does not have (L13, L14, origins),
never for program storage, which is always `i8`. A wide-arithmetic redesign
that stored words as `uint16_t` would bring host endianness into program
storage; the check then needs either byte-wise stores or a little-endian host
assertion.

### State with no address

CPU registers, flags, the stack pointer, promoted scratch and the carried-index
registers of the native lift have no memory address. They are outside the
place table and outside the omission list, which covers memory only. The
status byte pushed on the stack is memory once pushed. On the flat backend
`regs[]` is an array with provider-defined offsets and no address.

### Negative controls

A check of this kind is only evidence if it fails when the property is broken.
The four ways the rule names (moved, copied, mirrored, split) each need a
constructed output that the check rejects, and the mechanisms L1, L2, L6 and
L9 are ready-made sources of such outputs on `main`.

## The in-flight check

As described to me on 2027-01-02 (branch `layout-roundtrip`, which I did not
read beyond confirming it exists and had no commits beyond `main`):

- a **place table** compiled with the generated C, with rows of: pointer to a
  real C byte, space and bank, original address, count, stride;
- **completeness** taken from the object file's data symbols;
- checks of the **start image**, the **lockstep running image**, and
  **placement** (alias versus copy or mirror; adjacent original bytes adjacent
  in C unless instruction bytes lie between);
- a **closed list of omission reasons** (code, untouched, folded, promoted,
  dead, device), each verified against the reference run;
- **negative controls**: moved, copied, mirrored, split.

What this document adds for that work: the table of mechanisms L1–L19 as the
cases it has to classify, the per-target requirements above, and the
observation that L1, L2, L3, L6, L7 and L9 are on `main` today. If the check is
strict about adjacency it will fail on `main` for any program that gets a
lane; that is the check working, and PR #812 addresses only the record case.

## Enforcement today

| Test | Checks | Kind |
|---|---|---|
| `tests/test_portable_storage.py:715` `test_flat_storage_covers_touched_tables_in_place` | `placed` on hand-built groups | Unit, on the function |
| `:729`, `:740` | Operands stay with code; extents exclude instructions | Unit |
| `:785`, `:823` | Restart byte in its table; an overrun reads the variable behind the table | Small assembled programs, replayed |
| `tests/test_extents.py` (380 lines) | Writes past a short declaration against the original machine | Small programs |
| `tests/test_data_layout.py` (107 lines) | Names from a caller's layout appear in the C | Spelling |

None runs a real program, none reads the compiled object, and none fails when
a lane is introduced, because lanes are tested as a feature
(`tests/test_portable_storage.py:437`, `:459`, `:598`). The rule in
`docs/stack.md` and the lane tests contradict each other; see
[review.md](review.md#f3-stated-invariants-without-an-enforcing-test).

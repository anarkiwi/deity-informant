# Proposal: caller-decided names

Status: proposal for the owner's approval. Nothing here is built.

## Direction

The agreed direction, restated so the rest can be checked against it:

- The caller decides every name in the generated C.
- DI and `deity-informant-emitc` supply facts about each nameable thing, and
  guarantee the names used are valid C, unique per scope and consistent across
  compile units.
- Changing a name never needs a release and never changes the layout or the
  generated code.

In two steps:

1. **Identity first, byte-identical output.** Every analysis carries keys, not
   names. Keys are address-based where there is an address; a function's key
   includes its variant; a derived item is keyed `(relation, key)`. Names are
   produced in one place, by one function `spell(items)`, at emission.
2. **`names=` replaces `spell`.** The caller passes a function from the whole
   item table to a mapping from key to name (or just a mapping). There is no
   ordering contract. The `mlir_` prefix is reserved. A collision the caller
   asked for is an error; suffixes are only for defaults. `info["names"]`
   lists each item's key, kind, requested and final name, and parent. Quality
   metrics read `info["names"]`. `Item` lives in a public emitc module. The
   invariant test: two different namers give token streams equal under the
   renaming and identical stripped code and data sections.

I verified each claim below against the code at DI `ca9e8873` and emitc
`f934d9b`. Where I disagree with the direction, or think it is underspecified,
the section [Disagreements](#disagreements) says so.

## Why names are a problem today

Names are not a presentation layer in DI. They are how facts travel.

- An analysis that learns something ("this byte feeds the low half of a
  device's frequency register") writes it as a string (`freq_lo`).
- A later stage that needs the fact reads the string back
  (`endswith("_lo")`).
- A metric that wants to know whether the analysis succeeded looks at the
  string's shape (`data_XXXX` means it did not).
- A test asserts the string.

So a name has four jobs: identifier, fact, score and test oracle. Changing one
for the first job breaks the other three. That is why a rename needs a
release, and why [the review](review.md#f1-names-are-the-data-model) ranks
this first.

## Where names are data today

This is the core of the proposal: step one is "make every row below read a
key instead". The inventory is complete to the best of a systematic search
(`git grep` for string operations on names, callees, labels and roles in
`cgen/`, `smc/`, the flat backend and all of emitc); a site the search missed
would be one that compares names through a helper I did not recognize.

**P** produces a name by formatting. **C** consumes a name as a fact.
**U** is a uniqueness scheme.

### DI: producers

| # | Site | Name | Inputs it encodes | Step one |
|---|---|---|---|---|
| P1 | `cgen/emit.py:489`, `cgen/rendering.py:164` | `f{j}` | Rank of the function in the lift | Key `(function, entry pc, variant)`; `f{j}` becomes the default spelling |
| P2 | `cgen/portable.py:120` | `memory_{n}` / `data_{lo:04x}` | Ordinal or low address; `stable` flag | Key `(storage, space, low)`; both spellings are defaults selected by `stable` |
| P3 | `cgen/portable.py:151` | `carried_{low:04x}` | Low address | Key `(storage, space, low)`, role `carried` |
| P4 | `cgen/portable.py:785` | `{storage}_base` | Parent storage name | Derived `(origin, storage key)` |
| P5 | `cgen/portable.py:816` | `read_bus_window`, `read_volatile_window` | Bus flag | Key `(helper, volatile_read, bus)` |
| P6 | `cgen/portable.py:834` | `{storage}_{io_read,io_write,codechk,load,store}` | Parent storage name and callee | Derived `(access, storage key, callee, patches, bus)` |
| P7 | `cgen/portable_views.py:71` | `word_join` | Fixed | Key `(helper, word_join)` |
| P8 | `cgen/portable_views.py:99` | `read_{storage}_at`, `store_{storage}_at` | Parent storage name, direction | Derived `(indexed, storage key, direction)` |
| P9 | `cgen/portable_tables.py:15` | `lookup_{i}` | Creation ordinal | Key `(table, content hash)`; the ordinal is not stable |
| P10 | `cgen/portable_shifts.py:172` | `shift_{dir}_{mode}{width}` | Shift kind | Key `(helper, shift, dir, mode, width)` |
| P11 | `cgen/portable_tails.py:122` | `tail_{pc:04x}` | PC of the shared tail | Key `(tail, pc)` |
| P12 | `cgen/portable_devices.py:344` | `write_{stem}{_from_state,_io_only,}_{hi_lo,lo_hi}` | Device register name from the machine model, whether state is loaded, write order | Key `(device_write, register key, order, source)`; `order` and `source` become facts |
| P13 | `cgen/portable_devices.py:115` | `address_{register}` | Device register name | Derived `(address, register key)` |
| P14 | `cgen/portable_records.py:121`, `:113` | `records_{low:04x}`; fields `byte_{i}` or register names | Low address; device register names | Key `(record, storage key)`; fields `(field, record key, offset)` |
| P15 | `cgen/portable_records.py:155` | `{prefix}_offset` | Common prefix of several register names, found by splitting on `_` (`:25`–`:32`) | Derived `(offset, record key)`; the prefix computation moves into the default speller |
| P16 | `cgen/portable_selectors.py:83` | `{selector}_offset` | Selector name | Derived `(offset, selector key)` |
| P17 | `cgen/portable_inventory.py:563`, `:601`, `:610` | `{role}_{addr:04x}` | Role string and base address | Key `(view, space, base)`, role as a fact |
| P18 | `cgen/portable_inventory.py:575`, `:600` | lower-cased register name | Machine model | Sink fact on the item; name only in the speller |
| P19 | `cgen/portable_names.py:55` | `reg_{a,x,y}_{pc}` | CPU register and PC of the defining instruction | Key `(register_value, register, pc)` |
| P20 | `cgen/portable_names.py:20` | `scratch_{slot:04x}` | Scratch address | Key `(scratch, address)` |
| P21 | `cgen/portable_names.py:12`–`:15` | parameters `a`, `status` | Keyed by the function's type string `"(i8, i8) -> ()"` | Key `(parameter, function key, index)`, fact `register` |
| P22 | `cgen/portable_operands.py:73`–`:103` | `{name}_delta`, `_base`, `_input`, `_bits`, `low_bits`, `high_bits`, joined by `_or_` | Other items' names plus operation roles | Derived `(operand, role, sorted source keys)` |
| P23 | `cgen/portable_units.py:255`, `:267` | Files `{stem}_{entry}.c`, `{stem}_shared.c`, `{stem}_state.c` | Entry names | File names are caller-visible; keep, but derive from keys (see C9) |
| P24 | `cgen/portable_units.py:156` | `io_bus_read`, `io_bus_write` via `#define` | Host call names | Reserved host interface; list them as such |
| P25 | `cgen/layout.py:33`–`:36` | `{table}_at{k}`, `{table}_less{k}` | Caller's table name and offset | Derived `(view, table key, offset)` |
| P26 | `deity_informant/portable_mlir.py:401`–`:415` | `ram`, `regs`, `port_read`, `port_write`, `di_step`, `di_run` | Fixed | Fixed host interface of the flat backend; list as reserved |

### DI: uniqueness schemes

| # | Site | Scheme |
|---|---|---|
| U1 | `cgen/portable.py:121`, `:152`, `:786`, `:817`, `:835` | Append `_` while the name is reserved |
| U2 | `cgen/portable_devices.py:100`–`:106` | `{name}_{i}`, `i` from 1 |
| U3 | `cgen/portable_tables.py:15` | Next free `lookup_{i}` |
| U4 | `cgen/portable_units.py:253` | Append `_` to a file suffix equal to `state` or `shared` |

All depend on creation order, so two items' names depend on which was made
first.

### DI: consumers

| # | Site | Reads | Decides |
|---|---|---|---|
| C1 | `cgen/layout.py:34` | Table name ends `_lo`/`_hi` | Where the `_at{k}` suffix goes |
| C2 | `cgen/portable_inventory.py:556`–`:559` | `role = labels.get(key, role)`; then `role in ("global", "state", "table", "io_data")` | `weak`, hence whether the view gets points and a role-qualified name. `labels` holds device register names, so a register named `state` or `table` in a machine model changes the result |
| C3 | `cgen/portable_inventory.py:32` | `reg.name.partition("_")[0]` | Which registers form a bank |
| C4 | `cgen/portable_records.py:25`–`:32` | Splits register names on `_` | The record's name prefix |
| C5 | `cgen/portable_names.py:24`–`:29`, `:36`, `:50`–`:51` | Location strings `"register:N:kind"`, `"field_index"`, `"tables:`; callee starts `@read_` | Which value is a register's, which call is an indexed read |
| C6 | `cgen/portable_pairs.py:7`, `:59` | Location starts `"tables:`, `"words:` | Which call is a table read or word join |
| C7 | `cgen/portable_cost.py:50`, `:52` | Callee, `_` stripped, ends `_io_read`/`_io_write`/`_codechk` | How an op is counted in `info["emission"]`. A caller's storage or entry named `x_io_read` is miscounted |
| C8 | `cgen/portable_cost.py:69`, `:96`–`:99` | Location starts `"site:`; C lines ending `) {` | Site records and `#line` placement |
| C9 | `cgen/portable_units.py:253` | Entry name, `_` stripped, is `state` or `shared` | File naming |
| C10 | `cgen/portable_units.py:58` | `props.replace("function_type = (i8, i8) -> ()", …)` | Entry signature rewrite by text |
| C11 | `cgen/arithmetic.py:1136` | SSA name starts `%w` | Which values this pass made |
| C12 | `cgen/llvmopt.py:181`–`:224`, `:470`; `docker/di-state.cpp:19`–`:71`; `cgen/mlirprofile.py:16`–`:21` | `__ld.`/`__st.` prefixes, `.d`/`.s`/`.rLO_HI` suffixes | Memory effects in LLVM |
| C13 | `smc/structure.py:19`–`:79`, `:334`, `:503`, `:520`, `:797`, `:819` | Identifier shapes; see [verification.md](verification.md#structural-counters-read-names) | Eleven quality counters |
| C14 | `smc/quality.py:96` | `row["operation"].rsplit("_", 1)[-1]` | Read or write direction of an I/O site |
| C15 | `smc/selection.py:58` | Source line starts `STA $D4` | Which stores a reducer may delete |
| C16 | `cgen/portable_inventory.py:231`, `:239`, `:315`; `cgen/layout.py:111` | The literal `mlir_state` | State struct backing in inventory rows; reserved symbol |

C11 and C12 are internal encodings that never reach C. They are listed
because they are the same mechanism and step one's rule ("no stage reads a
name") should cover them or exempt them explicitly. I recommend exempting C12
(LLVM offers no other channel for per-callee facts short of metadata) and
fixing C11 (a set of created values is trivial to keep).

### emitc: producers, schemes and consumers

| # | Site (`deity_informant_emitc/`) | What |
|---|---|---|
| E1 | `compiler.py:151`–`:153` | **U**: prefix `mlir_`, grown with `_` while any module symbol starts with it. So the "reserved" prefix is not fixed today: a module symbol `mlir_x` makes it `mlir__` |
| E2 | `compiler.py:154`, `:318`–`:327` | **P**: `mlir_state`, `MLIR_STATE_MEMBERS_DEFINED` |
| E3 | `compiler.py:198`, `records.py:11` | **P**: `mlir_record_{logical}`, `mlir_record_{logical}_size` |
| E4 | `compiler.py:351`–`:353` | **P**: `{prefix}result_{types}`, members `field{i}` |
| E5 | `function.py:23`, `:78`, `:121`, `:144` | **P**: `block{i}`, `{prefix}arg{i}`, `{prefix}v{n}`, `.field{i}` |
| E6 | `outline.py:430` | **P**: `{prefix}{owner}_part{n}` |
| E7 | `semantics.py:301`, `:303` | **P**: `next_{label}`, `{prefix}load_{label}` |
| E8 | `semantics.py:316` | **P**: `record_index` |
| E9 | `flow.py:69`, `:96` | **P**: `{name}_base`, `{name}_delta` |
| E10 | `semantics.py:35`–`:41` | **U**: `{stem}_{n}` |
| E11 | `flow.py:52` | **C**: `lo.endswith("_lo") and hi == lo[:-3] + "_hi"` → the word's name is the stem. A caller's names decide whether two bytes are presented as one word |
| E12 | `semantics.py:303` | **C**: `label.startswith(prefix)` decides between two spellings |
| E13 | `compiler.py:62`–`:65`, `:281`–`:304` | **C**: validity: C keywords, library names, `INT`/`UINT` macros, leading `_`, the prefix, `block`/`field` plus digits |
| E14 | `compiler.py:285`–`:291` (`local_role`) | **C**: an inferred name that fails validity is silently dropped |
| E15 | `semantics.py` `_tag` | **C**: parses location names for view tags |
| E16 | `compiler.py:293`–`:305` (`define`) | Views are `#define name value`. **Macros are not scoped**: a view name equal to any local, parameter, label or struct member in the unit rewrites it |

E16 matters for the design: "unique per scope" is not enough while views are
macros. A view's scope is the translation unit and every scope inside it.

### The channel between them

DI passes emitc a `Semantics` (`semantics.py:10`–`:32`): `addresses`, `views`,
`records`, `indexed`, `parameters`, `sinks`, `values`, and
`flow=Flow(views, storage, outputs, origins, weak, joins)`. Every value in
those maps is a name string. There is no key. `portable_inventory.semantics`
(`cgen/portable_inventory.py:566`) builds it; `portable_units.compile_units`
rebuilds parts per unit (`portable_units.py:243`–`:250`).

### Consumers outside the family

sidlifter reads generated names: `mlir_state.` (`memorysites.py:212`,
`mosviews.py:45`, `wordstores.py:97`), `word_join` (`playernames.py:65`,
`mosviews.py:104`), `_lo`/`_hi` (`recovery/cells.py:46`, `:173`,
`recovery/layout_locals.py:31`), `state_` (`recovery/indirect.py:39`,
`recovery/modes.py:39`). It is pinned to DI 0.115.0 and emitc 0.3.0, so it
does not move until it chooses to.

### Tests

165 lines under `tests/` assert that a literal string is, or is not, in
generated text. By pattern: `memory_N` 31 lines, `mlir_state` 23, `_lo_hi` or
`_hi_lo` 18, `data_XXXX` 13, `word_join` 13, `global_`/`state_`/`table_XXXX`
12, `_io_read`/`_io_write`/`_codechk` 9, `reg_[axy]_` 6, `next_` 6,
`mlir_load_` 5, `lookup_N` 4, `records_XXXX` 3, `tail_XXXX` 2.

## Design

### Items

```python
@dataclass(frozen=True)
class Item:
    key: tuple            # stable identity, see Keys
    kind: str             # closed vocabulary, see Kinds
    default: str          # what spell() would produce today
    parent: tuple | None  # key of the enclosing item
    scope: str            # "unit", "function", "struct", "file"
    addresses: tuple      # ((space, bank, low, high), ...), empty if none
    ctype: str | None     # "uint8_t", "uint16_t", ...
    count: int | None
    stride: int | None
    roles: frozenset      # closed, versioned, device-neutral
    sources: tuple        # keys of items this reads from
    sinks: tuple          # keys, or host-interface identifiers, it writes to
    calls: tuple          # keys of functions called
    stable: bool          # whether key survives an unrelated change
```

`Item` is a frozen record of facts. It has no methods that spell.

### Keys

| Kind | Key | Notes |
|---|---|---|
| storage | `("storage", space, bank, low)` | `low` of the object |
| table (caller layout) | `("table", space, bank, origin)` | From `layout.Layout` |
| view | `("view", space, bank, base)` | |
| record, field | `("record", storage key)`, `("field", record key, offset)` | |
| function | `("function", entry pc, variant)` | Variant distinguishes folded copies and outlined parts |
| part | `("part", function key, ordinal)` | emitc outline; `stable=False` |
| tail | `("tail", pc)` | |
| parameter | `("parameter", function key, index)` | |
| local | `("local", function key, provenance)` | Provenance is `(register, pc)`, `(load, storage key)`, `(update, storage key)`, `(word, lo key, hi key)`; without one, `("temp", function key, n)` with `stable=False` |
| helper | `("helper", relation, *operands)` | `word_join`, shifts, access helpers |
| device write | `("device_write", register key, order, source)` | |
| host | `("host", name)` | `io_read`, `trap`, `mlir_state` members of the host ABI; not renameable, listed so the namer can avoid them |
| label | `("label", function key, block ordinal)` | `stable=False` |
| derived | `(relation, key)` | `origin`, `offset`, `address`, `load`, `next`, `base`, `delta` |

Address-based keys use `(space, bank, address)` for the reason given in
[layout.md](layout.md#address-identity).

### Roles

The closed vocabulary starts from what `portable_roles.py` already computes:
`predicate`, `selector`, `store_data`, `result`, `argument`, `parameter`,
`literal`, `indexed`, `copy`, `computed`, `pointer`, and the movement roles
`flag`, `counter`, `cursor`, `latch`, `sweep`, `accumulator`; plus
`word_low`, `word_high`, `carried`, `operand` (self-modified), `constant`.
It carries a version number in `info["names"]`.

Device identity is not a role. `io_data`, `io_selector` are roles ("this value
goes to a device"); *which* register is a sink: an identifier from the machine
model, in `sinks`. Today both are strings in one namespace (C2), which is the
bug.

### The call

```python
names: Callable[[Sequence[Item]], Mapping[tuple, str]] | Mapping[tuple, str] | None
```

- Called once per translation, with every item of every unit and state.
- A key absent from the result takes its default.
- A requested name that is invalid C, starts with `mlir_`, equals a host name,
  or collides with another requested name in an overlapping scope raises
  `ValueError` naming both keys.
- A default that collides with a requested name or another default gets a
  suffix. Suffix assignment is by sorted key, not by creation order.
- The result is recorded in `info["names"]`:
  `[{key, kind, parent, requested, final, default, roles, stable}]`.

### Scopes

Because of E16, a view implemented as a macro has scope "unit, and everything
inside". Two ways to make "unique per scope" true:

1. treat every macro name as colliding with every identifier in the unit; or
2. stop emitting views as macros where a `static inline` accessor or a
   pointer constant serves.

The first is simple and slightly restrictive. The second changes generated
code and belongs to a later release. Step two should ship with the first.

### Metrics

`smc/structure.py`'s naming counters (C13) are replaced by counts over
`info["names"]`: for each kind, how many items exist, how many have a
non-empty role set, how many have sources or sinks. These measure what the
analysis found, which is what the current counters were trying to infer from
spelling. Whether the caller then chose a good word is the caller's business
and is not a DI metric.

Structural counters (gotos, nesting, casts) are unaffected: they never read
names.

### The invariant test

For two namers `N1`, `N2` over the same input:

1. Tokenize both C outputs **after preprocessing** (views are macros). The
   token streams are equal under the bijection `N1(key) ↔ N2(key)`.
2. Compile both with the same flags, strip symbols; code and data sections are
   byte-identical.
3. `info` is equal except `info["names"][*].requested`/`.final` and text that
   embeds names (file names, source maps keyed by file).

Namers to use: the default; a key-hash namer (`n_<hash>`); and an adversarial
namer built from the tables above: names shaped like other kinds' defaults
(`data_1000` for a function, `word_join` for a local), pairs `x_lo`/`x_hi` on
unrelated bytes, `state`, `shared`, `block1`, `field2`, `a_io_read`,
`mlir_load_x` (must raise), a C keyword (must raise), two equal names in one
scope (must raise). Each row of the consumer tables is one adversarial case.

## Step one, by site

Step one changes no output. Its test is `tools/cgenref.py` showing identical
C for the whole suite, in DI and in emitc.

| Sites | Change |
|---|---|
| P1–P25, E2–E9 | The producer creates an `Item` with a key and facts and registers it; the f-string moves into `spell`. Each stage refers to other items by key |
| U1–U4, E1, E10 | Deleted from the producers. `spell` reproduces them. To stay byte-identical it must replay creation order, so each item records a creation ordinal that only `spell` may read |
| C1 | `Table` gets a `half: "lo" | "hi" | None` field set by the caller or by the layout loader from the suffix, once, at the boundary |
| C2 | `labels` carries sink keys; `weak` tests the role, never the label |
| C3, C4 | The machine model supplies register grouping (`retrochipmap` has parts and banks); the `_` splits move to the speller for the name and are removed from the decision |
| C5, C6, C8, E15 | Location tags stay as the transport through `mlir-opt` (there is no other), but are written and parsed by one module with one grammar, carrying keys |
| C7, C9, C16 | Compare keys or kinds |
| C10 | Rewrite the parsed type, not its text |
| C11 | Keep a set |
| C12 | Exempt; document the grammar beside `di-state.cpp` |
| C13, C14 | Read `info["names"]` and inventory fields |
| C15 | The generator tags its output stores; the reducer reads the tag |
| E11 | `Flow` gains `words: {(lo key, hi key): word key}` supplied by DI. emitc stops inferring. Until [wide arithmetic](wide-arithmetic.md) exports word identity, DI fills it with exactly today's suffix rule, in one function |
| E12, E14 | Follow from items: a load's spelling is the speller's choice; a rejected name is an error or a recorded fallback in `info["names"]`, never silent |
| `Semantics` | Every name-valued field becomes key-valued. This is an emitc API break: emitc 0.4 |

## Dependency on wide arithmetic

Which words exist is decided in five places today, one of them by name
(E11). The naming work cannot fix that; it can only isolate it. Step one
introduces `Flow.words` and one DI function that fills it. The wide-arithmetic
redesign then replaces that function's body. The interface between the two
pieces of work is: `word` items with keys, and `word_low`/`word_high` roles on
the byte items.

## Disagreements

1. **"Whole item table in" needs a two-phase emitc, and the call cannot live
   in `emit`.** emitc creates items (locals, parameters, labels, parts) while
   it compiles each function, interleaved with printing
   (`compiler.py:388`–`:389`). DI calls `emit` once per unit and once per state
   header (`portable_units.py:188`–`:252`), and the same storage must get the
   same name in all of them. So the namer has to be called once, by DI, over
   the union of items from every unit. That requires emitc to expose
   `plan(module, options, semantics) -> (Plan, items)` and
   `print(plan, names) -> Result`. "`names=` replaces `spell`" as one argument
   to `emit` does not give consistency across units.

2. **`mlir_` cannot be simply "always reserved".** Today it is not fixed (E1),
   and three things carrying it are exactly what a caller wants to name: the
   state struct (`mlir_state`), record struct tags (`mlir_record_X`), and
   named loads (`mlir_load_{label}`, which embeds a caller's word inside a
   reserved-prefix identifier). I propose: those three become items with
   ordinary defaults; the reserved prefix covers only identifiers that have no
   item; and the prefix stops growing (a module symbol starting `mlir_` is an
   error at the DI boundary).

3. **Byte-identical step one forces an ordering contract internally.** The
   uniqueness schemes depend on creation order. Reproducing them exactly means
   `spell` sees creation order. That is acceptable as a private detail of the
   default speller, but it should be dropped at step two (suffix by sorted
   key), which changes defaults once. "No ordering contract" and
   "byte-identical" cannot both hold across that boundary; the plan should say
   the one deliberate change of defaults happens at step two.

4. **Not every item has a stable key.** SSA temporaries, block labels and
   outline parts have ordinals that move with any change to the optimizer. A
   mapping keyed on them breaks on the next release, which contradicts
   "changing a word never needs a release" from the caller's side. Hence
   `stable: bool`. A caller should name stable items; unstable ones get
   defaults, or names computed from facts by a callable.

5. **Storage keys move with analysis precision.** An object's `low` is the
   lowest address any access may reach, so a sharper or blunter analysis
   shifts it, and PR #812 and the layout round-trip work change object
   boundaries on purpose. Callers should name *tables* (address ranges they
   declare) and let objects derive from the tables they contain. The item for
   an object should list the table keys inside it so a namer can do that.

6. **Quality metrics should score facts, not names at all.** The direction
   says metrics read `info["names"]`. If that means "count items whose final
   name differs from the default", a caller who passes a hash namer scores
   perfectly. The useful measure is how many items have roles, sources or
   sinks. I would remove "anonymous name" as a metric concept.

7. **A default namer with machine vocabulary has to live somewhere.** Today's
   names `freq_lo`, `write_freq_hi_lo` come from `retrochipmap` register names
   through DI. Under the direction DI supplies the sink key and the caller
   spells it. The behaviour users have now needs a shipped default speller
   that takes a machine model. It belongs in DI (which already depends on
   `retrochipmap`), not in emitc, and must be an ordinary `names=` callable
   so it proves the interface is sufficient.

8. **Views as macros undermine "unique per scope"** (E16, above). Step two
   must define macro scope as the whole unit.

## Risks

- **Byte-identity is expensive to hold** across about 35 producer sites and
  two repositories. Mitigation: convert one producer at a time behind
  `cgenref`, emitc first.
- **emitc API break.** `Semantics` changes type. DI pins `>=0.3,<0.4`, so
  emitc 0.4 and the DI release that needs it move together; sidlifter is
  pinned and unaffected until it upgrades.
- **Hidden consumers.** The consumer tables are from search. The adversarial
  namer is the check: any site that still reads a name fails the invariant
  test.
- **Boundary checks.** `Item` in a public emitc module keeps DI → emitc one
  way. DI imports emitc lazily inside functions today
  (`cgen/portable_units.py:181`, `cgen/portable_inventory.py`, `semantics`);
  a module-level `from deity_informant_emitc.items import Item` is compatible
  with `lint-imports`, `deptry` and the bare-install check, since emitc is a
  core dependency.
- **In-flight work.** The peer's uncommitted changes on `original-layout` add
  one more `_lo`/`_hi` suffix test in `cgen/`. It should be written against
  `Table.half` once that exists.

## Open questions

1. Is a per-file name (P23) an item, or part of the `Output` options?
2. Do entry names (already the caller's, via `--entry PC:NAME`) go through
   `names=`, or stay where they are and appear as requested names?
3. Should `names=` see items for the host ABI at all, or only a reserved set?
4. Is one deliberate change of default spellings at step two acceptable
   (disagreement 3)? If not, creation order becomes a permanent contract.
5. Does the flat backend take part? It has six fixed symbols and no items
   today.
6. Who owns the role vocabulary's version: emitc (where `Item` lives) or DI
   (which computes roles)?

## Migration order

1. emitc: `Item`, keys and a private `spell` for E2–E10; `plan`/`print` split;
   output identical. Release 0.3.x.
2. DI: one producer at a time (storage first, since most derived names hang
   from it), each registering items and deferring to `spell`; `cgenref`
   identical at each step.
3. DI consumers C1–C10, C16 to keys. `Semantics` to keys: emitc 0.4, DI minor.
4. `Flow.words` (E11) with the suffix rule isolated in DI.
5. `info["names"]`; metrics C13–C14 read it; delete the patterns in
   `smc/structure.py`.
6. Tests: replace the 165 spelling asserts with asserts on `info["names"]`
   facts, or on spelling through an explicit test namer.
7. Step two: `names=`; sorted-key suffixes; the invariant test with the
   adversarial namer; the shipped machine-model speller as the default.
8. sidlifter moves to `names=` and drops its name parsing.

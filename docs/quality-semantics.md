# Semantic quality counters

Pass the [standalone inventory](portable-inventory.md) collected during
translation to `deity_informant.smc.semantics.analyze`. Its counters extend
[`smc.metrics.recovery`](smc-scenarios.md#checking-regressions). Count each
surviving operation once even when several machine instructions share it.
Each ratio needs a nonzero population.

| Numerator | Population | Interpretation |
|---|---|---|
| `paired_words` | `words_considered` | Emitted joins with proven low and high byte origins. Other emitted joins have composition counters. |
| `paired_table_accesses` | `tables_considered` | Emitted memory references whose addresses use a paired word. Ordinary storage references also contribute to the population. |
| `array_views_recovered` | `array_candidates` | Fixed-base byte-indexed operations on array storage with a mapped C site and a complete certified index range or set. |
| `record_groups_recoverable` | `record_groups_considered` | Parallel fields sharing a selector, as defined below. |
| `indirect_views_recovered` | `indirect_data_accesses` | Non-raw indirect region references with a fixed offset, paired table or certified array footprint. |
| `movements_recovered` | `movement_candidates` | Classified updates among surviving memory stores with known targets. |
| `classified_nonscratch_bytes` | `nonscratch_bytes` | Mutable storage with at least one role after excluding padding and certified scratch. This includes bytes with unknown lifetime. |
| `ssa_scratch_bytes` | `scratch_bytes` | Distinct scratch addresses held only in SSA among all represented scratch addresses. |
| `promoted_smc_operands` | `readable_smc_operands` | Mutable instruction operand bytes represented as scalars or fields. Unread operands are separate. |

## Arrays and pointers

`sparse_array_accesses` counts operations whose proven footprint has gaps.
`strided_array_accesses` counts operations on regularly spaced physical
lanes. The two can overlap. A group comprises all candidate accesses in
one function using the same SSA byte selector with at least two different
bases. Each field needs the same complete logical index set, with at least
two indices and disjoint physical addresses across fields.
`record_fields_recoverable` counts distinct bases within qualifying groups.
This is evidence for a possible record layout. It does not establish the
original source type or whether C emitted a structure.

An indirect region reference requires indexed-indirect or indirect-indexed
addressing at every contributing PC. Count the actual data accesses separately
from `indirect_pointer_reads` and `indirect_unknown_slots`. The population
excludes scalar, isolated field and device accesses.

## Storage and transitions

Count the first state layout and its immutable windows. `immutable_bytes`
includes allocated space. `padding_bytes` sums holes across both writable
and immutable storage, including unused window tails.
`duplicate_immutable_bytes` counts copies beyond the first of each logical
machine address across immutable objects, excluding padding.

`movement_*` gives the counter, cursor, flag, latch, accumulator and sweep
breakdown. `indexed_objects` groups indexed updates by base. Cursor selection
failures are split by `cursor_rejected_*`. Proven position steps use
`cursor_step_advance`, `cursor_step_carry` or `cursor_step_carry_trap`.
`position_reads_without_step` includes ordinary probes. An indexed read
alone supplies no evidence of an intended advance.

I/O counters distinguish named, group, field, bank, volatile window and raw
forms. SMC counters separate scalar, field and unread bytes. Unlifted bytes
are split by family, indexed, pointer and unknown access.

For each promoted operand byte, `operand_sinks` lists distinct SSA consumers.
`smc_sink_*` counts bytes feeding each category, including predicates, selectors,
arguments and device writes. A byte may feed several kinds of consumer.
`smc_operands_without_sink` counts promoted bytes with no known consumer.

## Register and state provenance

The machine model supplies each indexed register's name, index, base,
stride and selector label through `devices.Named`. The C64 adapter uses
Vagrant Moses for the register groups. A table lookup can become a direct
selector when every reachable offset equals its index times the group
stride, the model identifies every resulting member, the table is stable
across initial states and the certified program never writes its cells.
Other addresses keep the original calculation.

An ordered word accessor requires complementary byte extractions of one
SSA word for adjacent low and high registers of one group with the same
selector. Its body preserves the observed order of state stores, bus
reads and register writes. Intervening effects prevent extraction.
Equivalent helper bodies share a definition and retain all source sites.

Public inputs follow the entry ABI. DI supplies EmitC with exact layout
symbols and views, canonical device write destinations, and the roles of
selector and word operands in ordered transfers. Bus cycles carry no
device value role. DI verifies each byte join before splitting the program
into translation units, so a caller can use that proof even when the
definition is in another file.

EmitC can refine private CPU register names and generic record indices
using value flow. Proven selector offsets and field indices keep their
names. Merged values can lack a unique role. A byte
assigned a constant can still be persistent mutable state. The fallback
`global_XXXX` records its address and leaves the meaning unresolved.
A supplied layout can name the byte explicitly.

Private byte parameters can carry register offsets directly. For a
parameter used to form an indexed device address, DI examines every
call and follows forwarded parameters back to their callers. Every
connected parameter must be private to the unit. All literal offsets
must select known members of the same geometry at every use. DI passes
the logical index along those edges and reconstructs the byte offset for
ordinary memory access. Exported functions, unknown inputs and conflicting
group layouts retain their original arguments.

## Counted shifts

A pure loop with a one-bit logical shift and byte decrement can use a
bounded shift helper when only the shifted result escapes. A test for
zero after the decrement performs 256 steps from a zero initial byte.
If a unique entry guard bypasses the loop for zero and forwards the
unchanged value to the same exit, the effective count is the original
byte. The sign-tested variant instead executes one extra step up to
and including an initial count of 128, and one step above it. The helper
clamps to the original width and shifts a widened unsigned value.

## Modified instruction names

The naming pass preserves supplied layout names. For an otherwise unnamed
modified scalar or indexed field it follows SSA payloads through block
arguments, selections and arithmetic. Device outputs take precedence over
copies into other state. A unique destination and operation can identify
a counter source, an addend or bits combined into a register. A low or
high nibble requires nonzero fetch evidence confined to that half of the
byte and no independent data reads. Logical word names come from the
device model.

Ambiguous destinations fall back to the instruction provider's decoded
bindings. For example, a modified immediate input to a load and a byte
selecting among opcode variants have different names. An indexed field
shares one name across its members. Instance projections identify operand
loads even when there is no corresponding data bus read. The `smc_operands_without_sink` count includes
`smc_store_only_operands`, where the lift writes the promoted object and
no surviving load reads it through any alias. The remainder is reported
as `smc_unexplained_operands`.

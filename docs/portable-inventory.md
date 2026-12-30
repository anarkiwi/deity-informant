# Standalone storage inventory

The inventory describes the addressable objects of the executable module.
Each `layouts` entry uses its state header's window origins. A physical
allocation appears once, even if several functions or byte views share it.
`bytes` includes alignment holes inside a storage object. Packed lanes
list their original `addresses` in element order. The physical count
includes unused padding but the evidence for an address never extends
from a neighboring element into padding.

The `sites` of each writable object report instruction PC, access direction,
whether the instruction reaches multiple addresses and the addressing mode.
`role_addresses` maps a role to the bytes with evidence for it. Roles follow
SSA dependencies through arithmetic, block arguments and cycles to concrete
uses such as a selector, predicate, device value or stored data. Bytes
without a read sink can take their role from a store's immediate producers.
For example, `indexed_store` means the stored byte came from an indexed
load. Pointer bytes require indirect addressing and a witnessed pointer
slot. A storage role describes data flow, independently of persistence.
Only certified scratch addresses contribute to scratch lifetime.

The `region_uses` records retain the operation's PCs, direction, interval
and target evidence. `basis` distinguishes one common storage role from
the access's own SSA evidence. A raw use keeps its rejection reason.
The `io` records distinguish individual registers, indexed group members,
a field shared by several members and accesses confined to a device bank.
Both primary and explicitly added banks are eligible. A mirrored address
can establish a bank without identifying a specific register. Unresolved
device accesses stay raw. These records describe the calls and storage
that survive lowering. They do not rewrite the printed C or enlarge
the certificate's execution scope.

When the emitted state is a structure, `mlir_state` is the physical
allocation. Its member rows retain their own machine addresses, views,
roles and byte offsets in declaration order. The root unions the member
evidence. The layout lists every unclassified member even when another
member has a known role. For a dedicated stack page, the `stack` role
requires a stack instruction and an address constructed from the page
base and a zero extended byte. Its instruction sites identify the stack
use without claiming every byte of the page was touched.

An unused read which could target RAM or a device calls
`read_volatile_window`. The helper tests the complete volatile ranges,
performs the original host read inside them and needs no RAM object
outside them. Such sites have form `volatile_window`, the exact half-open
ranges under `windows`, and no inferred data targets. The certificate's
instruction data accesses cannot stand in for discarded bus reads.

## Word and table identities

An operation needs a matching source location in the emitted C. A table
operation also needs a matching memory object. A word with paired sources
carries the low and high byte evidence. A computed word records its
composition independently of whether the join survived.

For an indexed access, `storage.region` identifies the allocation or member.
`offset` is a physical element offset. For byte-indexed views `base` is the
logical address at index zero. The compiler groups accesses to the same base
and checks each folded copy against the certificate. A complete view reports
`first_index` and `length`. Sparse views list the reachable byte indices
relative to the base. A stride gives the spacing of physical elements in
machine memory. Overlapping views share a component only if their exact
target sets intersect directly or transitively.

`indexed_accesses_without_table_identity` counts accesses without a paired
table name, including ordinary state arrays and stores. Use
`indexed_accesses_without_storage_identity` for accesses that also lack
a recognized storage class. The two counters answer different questions.
A direct use of a packed field can have a fixed physical index even when
other uses of the same field have variable indices.

## Sequence positions

`cursors` records sentinel selections. The continuation must be the same
SSA position as a sequence address component, allowing unsigned widening.
The reset condition requires equality or inequality with a byte literal
or a read of an immutable singleton initialized to the same byte in every
state module. The choice may be a select, convergent control flow with
one reset value on every returning path, or writes of a stepped position
and its reset to the same cell. A trap path cannot reach a merge. Each
selection retains its function, callers, sentinel, position and reset or a
rejection reason. A shared selection counts once regardless of caller count.
`position_reads` separately counts surviving sequence probes. A step needs
an immediate increment with evidence of writeback to the original cell,
reuse at the same base, a split word advance with both stores, or a low-byte
store and a trap on carry. Other reads retain `no_proven_step`.

## State transitions

`movements` reports stores whose incoming values all support a common
update. An update uses the original SSA address or the same constant
base plus the same unsigned byte selector. Equality of the observed
address sets alone cannot prove a read and write address identical.
The report follows block arguments and selects. Constant additions
and subtractions give a counter, or a cursor when the value supplies a
memory selector. A low-bit mask can bound such a step. A constant XOR
identifies a flag. A variable increment or decrement computed from
disjoint loads gives an accumulator, with both directions giving a
sweep. An indexed replacement from literals or disjoint loads is a
latch. Each decision records the store, address, target cells and operations.

`indexed_objects` groups these transitions by the original byte-indexed
base. A write split between scalar operands and an array retains all
its destinations and the individual source and sink roles of each part.
These are logical views and add no allocations. Scratch promoted to SSA
appears in `ssa_scratch` and contributes no bytes to a physical object.

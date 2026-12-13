# Dataflow framework

`deity_informant.flow` is the one framework the analyses of a program and of its certified
runs are written on: the index ranges and value flow (`ranges`), the reaching definitions,
types and copies of table extents (`extents`), and the stored-first bytes of the C generator
(`cgen.stored_first`).

| Module | What it holds |
| --- | --- |
| `flow.semantics` | each opcode's roles and dependences, compiled from its P-Code |
| `flow.lattice` | the lattices: `ByteSet`, `Bits`, `Interval`, `MustSet`, `Tags`, `Flat`, `Why`, `Map`, `Stack`, `Product`, `Links` |
| `flow.graph` | `Graph` (`of_lift`, `of_facts`, `of_ir`) and `UnionFind` |
| `flow.solve` | `solve`, its `Result` and `Summaries` |
| `flow.memory` | the memory oracles `CodeOnly` and `Facts`, and `check` |

## Semantics

`semantics.deps(op)` runs an opcode's P-Code (`lifter.template`) symbolically once: every
register, flag and data byte it sets maps to the registers, flags, loaded bytes and operand
bytes its value came from, in the order the P-Code sets them, and each data access to the
inputs of its address. A loaded byte is a slot `("L", k)` (the `k`-th byte its data loads
read), a stored one `("S", k)`, an operand byte `("O", offset)`. A load's value depends only on
the bytes it reads, a store's byte only on the value stored, and the bus-only accesses
(`lifter.bus_only`) have no data use. `semantics.instance(op, loads, stores, operands)` binds
the slots at an instruction: the locations its accesses reached (a slot past them is none) and
the operand bytes a store may patch. It is jennings `dataflow.flow` without lifting each
instruction again.

`semantics.role(op)` reads the opcode's roles off the same run: its mnemonic, mode and length,
the registers and flags it reads and writes, its data loads and stores (none through the stack
pointer), whether it stores where it loads, its stack use (`push`, `pull`), its control kind
(`lifter.Template.ctrl`), whether it sets the carry from a register it leaves (`compares`), the
register a store copies (`stored`), the step a stored byte takes from the loaded one (`mstep`),
whether a store's address may take the stored value (`wild`: `SHA`, `SHX`, `SHY`, `TAS` on a
page cross), the outputs it sets to constants (`const`), and its value class:

| Class | Opcodes | Read off |
| --- | --- | --- |
| `inert` | stores, flag and decimal flag sets, `NOP`, jumps, calls, returns, branches | no register, carry, N or Z written |
| `load`, `lax` | `LDA`/`LDX`/`LDY`, `LAX` | a register (both `A` and `X`) set from the loaded byte or operand |
| `move` | `TAX`, `TAY`, `TXA`, `TYA` | a register set from another |
| `step` | `INX`, `INY`, `DEX`, `DEY` | a register plus or minus one |
| `logic`, `anc`, `alr` | `AND`/`ORA`/`EOR`, `ANC`, `ALR` | `A` combined with the operand by the bitwise operation (and the carry set) |
| `shift` | `ASL`/`LSR`/`ROL`/`ROR` of `A` | `A` shifted by one, through the carry where it rotates |
| `arith` | `ADC`, `SBC` | `A` with the carry, Z of a sum or a difference |
| `compare` | `CMP`, `CPX`, `CPY` | the carry from a register it leaves |
| `carry` | `CLC`, `SEC` | the carry alone, a constant |
| `nz`, `flags` | `INC`/`DEC`/`BIT`; `DCP`, shifts of memory, `RTI` | N and Z, or the carry too, but no register |
| `push`, `pull`, `sp` | `PHA`/`PHP`, `PLA`/`PLP`, `TXS`/`TAS` | stack accesses, the stack pointer set |
| `clobber` | the other undocumented opcodes, `TSX` | registers of no modelled value |

Whether an operation's result is a new value or a copy of an input's (`semantics.DERIVED`)
stays a mnemonic set: it decides where a value flow edge ends, not what the value is.
`tests/test_flow_semantics.py` checks every opcode's dependences against jennings
`dataflow.flow` and its roles against the mnemonic tables they replace.

## Values

`semantics.values(op)` compiles an opcode's P-Code once into a straight-line program over
named inputs: the registers `A`, `X`, `Y`, `SP`, the flags `C`, `Z`, `I`, `D`, `V`, `N` (the
decimal flag included, so `ADC`/`SBC` in decimal mode are exact) and `M`, the one byte its
data comes from (`m`: the immediate operand, the data load, or the pulled byte; the load of an
indirect mode's pointer bytes is address, not data). Each output (`A`, `X`, `Y`, `SP`, the
flags, `S` the stored byte) maps to the inputs it reads, or None where its value depends on a
byte the program does not model (another load, a patched operand): that output is any value.
`semantics.evaluate(op, env)` runs the program over numpy arrays of input values, and
`semantics.table(op, out)` is the output over every member of its inputs, one array axis per
input, built in one vectorised pass and cached.

`semantics.image(op, sets)` maps value sets of the inputs (a byte's a 256-bit int, a flag's two
bits) to each output's values by indexing the tables with the sets' members, and gives each
branch flag's preimages: per flag `C`, `Z`, `N`, `V` the opcode sets and register it relates to
(the register it writes from the same inputs, or reads and leaves), the register's values
where the flag ends 0 and where it ends 1. A branch on the flag keeps the register's values on
each edge exactly. Input combinations past `semantics.LIMIT` give every value. The index-range
analysis (`ranges`) transfers every opcode by its image; `tests/test_flow_semantics.py` checks
each table against a concrete run of the opcode's P-Code.

## Lattices

A lattice has `bottom`, `top`, `join`, `meet`, `leq` and `widen` over plain values: a
`ByteSet` is a 256-bit int (bit `v` byte `v`, with `image`, `pairs`, `roll`, `below`, `stride`),
`Bits` any int bitset, `MustSet` a frozenset (None every element, joined by intersection),
`Tags` `{tag: why}` (each tag keeps its least why), `Flat` one value (None any), `Interval`
`(lo, hi)`. `Why(L)` pairs an element of `L` with its reasons, dropped at `L`'s top: the side
channel carrying the reason strings. `Map(L)` holds an element per key (a missing key top or
bottom), `Stack(L, depth)` a bounded stack, `Product` tuples. `ranges.RegState` builds the
index-range state from them.

`Links` relates values through shared roots: `(roots, links)`, each root the bytes it may hold
and each linked slot (a register, a stack item, a stored byte) per value of its root the bytes
it may hold there. The slots linked to one root hold together their entries of one of its
values, so narrowing one slot (`narrow`) keeps the root to the values it allows and every other
slot to their entries; a slot of no link holds its values independently. `root` starts a root
at a slot, unlinking the slots of an earlier one of the same name; `mapped` carries entries
through a function of the byte. Two states join the links both hold to one root, entry by
entry: the join is sound whichever instance of the root each path holds, since each state's
values are those of some root value.

## Graphs

A `Graph` holds nodes in order with their `forms` and successors, its `entries`, its `calls`
(`{node: (callees, return node)}`), the returns of each callee (`rets`) and each callee's
`maydef` registers; `pred`, `rpo` (each entry a root, unreached nodes after), `heads` (loop
heads), `block(n)`/`blocks` (straight runs) and `reversed()` follow. `Graph.of_lift` reads a
lift's instruction starts, `Graph.of_facts` the certified runs' executed instructions and edges
(its `exits` the returns with no edge), `Graph.of_ir` a lifted function's blocks. The facts'
graph is built once (`extents.Program.graph`) and shared by the reaching definitions and the
copies; the value flow runs over its `called()` copy, whose calls are the `JSR`s of one
executed target and whose returns the `RTS`s their bodies reach, wherever every edge the runs
take from such a return reaches a return node of a caller (a routine whose return the runs
take elsewhere, having pushed another address, keeps its calls as edges), each callee's
`maydef` the registers its body and its callees' may write; so a register a routine never
writes keeps each caller's values across its call. The code ranges are the lift's
(`Graph.of_lift`).

## Solving

The worklist is native: `solve` hands the graph, the lattice and the client's functions to
`_native.flow.solve`, which steps it on the di-flow crate's `Worklist` (*Layout* in
[native](native.md)) and calls back into Python for each transfer, refinement, join, widening
and summary; the states stay Python values. di-lift's value-set analysis (`vsa`) runs on the
same crate's `Fixpoint`.

`solve(graph, lattice, transfer, init, direction, refine=, calls=, widen=, order=, orphans=)`
gives the fixpoint of `transfer(node, state) -> [(tag, out)]` (one out-state per form; tag
`"return"` returns to the callers) from `init` `{node: state}`, each edge's state refined by
`refine(node, tag, successor, out, state)` (None: the edge is infeasible). `calls`
(`Summaries(enter, leave, unknown)`) starts each callee from every call's state and returns
its joined exit; a caller's return is requeued only when a callee's exit changes. Widening is
off unless asked: the fixpoints are the least. Orders: `rpo` (a priority worklist in reverse
postorder), `fifo`, `lifo` (a stack of every change); `orphans` starts every node no
reached node leads to, again after each fixpoint. The `Result` gives `IN`, `edge(node,
successor)`, `exit` per callee and `stats`, the steps per node.

The clients:

- **Code ranges and value flow** (`ranges`): forward over `of_lift` or `of_facts` with
  `RegState`, calls by summaries, branch edges refined (a table load's rows narrow its index),
  orphans knowing nothing.
- **Reaching definitions** (`extents.Program`): forward `Bits` in `rpo` over the facts' graph,
  each exit reaching the entries through memory only; a second solve refines each edge where
  the first's definitions say a branch finds a register zero to a literal zero, so both are
  plain monotone solves; `inductions` read them.
- **Types** (`extents.Flow.types`): backward `Tags` over the value flow, each tag keeping its
  least instruction, so the whys do not depend on the order.
- **Stored first** (`cgen.stored_first`): forward `MustSet` over each function's `of_ir`,
  callees by their summaries, recomputed only where a callee's summary changed.

## Memory

Run facts reach an analysis only through a memory oracle: `CodeOnly(consts, volatile)` knows
the code's constant bytes and the bytes it follows (none of the stack page or the volatile
ranges); `Facts(P)` adds the value flow, per memory operand the bytes it holds in the runs,
per indexed load a row of its entries' bytes per index (`operand_values`), and per store
the bytes the bytes it writes hold (`stored_values`, the facts' cells): a store's byte is one
of them. `check(ranges,
observed)` lists the sites a run indexes outside their code range.

# Dataflow framework

`deity_informant.flow` is the one framework the analyses of a program and of its certified
runs are written on: the index ranges and value flow (`ranges`), the reaching definitions,
types and copies of table extents (`extents`), and the stored-first bytes of the C generator
(`cgen.stored_first`).

| Module | What it holds |
| --- | --- |
| `flow.semantics` | each opcode's roles and dependences, compiled from its P-Code |
| `flow.lattice` | the lattices: `ByteSet`, `Bits`, `Interval`, `MustSet`, `Tags`, `Flat`, `Why`, `Map`, `Stack`, `Product` |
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

The class says which approximation the index-range analysis transfers the opcode by; the
values themselves are that analysis' (`ranges`). Whether an operation's result is a new value
or a copy of an input's (`semantics.DERIVED`) is value semantics and stays a mnemonic set.
`tests/test_flow_semantics.py` checks every opcode's dependences against jennings
`dataflow.flow` and its roles against the mnemonic tables they replace.

## Lattices

A lattice has `bottom`, `top`, `join`, `meet`, `leq` and `widen` over plain values: a
`ByteSet` is a 256-bit int (bit `v` byte `v`, with `image`, `pairs`, `roll`, `below`, `stride`),
`Bits` any int bitset, `MustSet` a frozenset (None every element, joined by intersection),
`Tags` `{tag: why}` (each tag keeps the first why), `Flat` one value (None any), `Interval`
`(lo, hi)`. `Why(L)` pairs an element of `L` with its reasons, dropped at `L`'s top: the side
channel carrying the reason strings. `Map(L)` holds an element per key (a missing key top or
bottom), `Stack(L, depth)` a bounded stack, `Product` tuples. `ranges.RegState` builds the
index-range state from them.

## Graphs

A `Graph` holds nodes in order with their `forms` and successors, its `entries`, its `calls`
(`{node: (callees, return node)}`), the returns of each callee (`rets`) and each callee's
`maydef` registers; `pred`, `rpo` (each entry a root, unreached nodes after), `heads` (loop
heads), `block(n)`/`blocks` (straight runs) and `reversed()` follow. `Graph.of_lift` reads a
lift's instruction starts, `Graph.of_facts` the certified runs' executed instructions and edges
(its `exits` the returns with no edge), `Graph.of_ir` a lifted function's blocks. The facts'
graph is built once (`extents.Program.graph`) and shared by the code ranges, the value flow,
the reaching definitions and the copies.

## Solving

`solve(graph, lattice, transfer, init, direction, refine=, calls=, widen=, order=, orphans=)`
gives the fixpoint of `transfer(node, state) -> [(tag, out)]` (one out-state per form; tag
`"return"` returns to the callers) from `init` `{node: state}`, each edge's state refined by
`refine(node, tag, successor, out, state)` (None: the edge is infeasible). `calls`
(`Summaries(enter, leave, unknown)`) starts each callee from every call's state and returns
its joined exit; a caller's return is requeued only when a callee's exit changes. Widening is
off unless asked: the fixpoints are the least. Orders: `rpo` (a priority worklist in reverse
postorder), `fifo`, `lifo` (a stack of every change), `rounds` (round-robin in reverse
postorder, each state recomputed from its predecessors); `orphans` starts every node no
reached node leads to, again after each fixpoint. The `Result` gives `IN`, `edge(node,
successor)`, `exit` per callee and `stats`, the steps per node.

The clients:

- **Code ranges and value flow** (`ranges`): forward over `of_lift` or `of_facts` with
  `RegState`, calls by summaries, branch edges refined (a table load's rows narrow its index),
  orphans knowing nothing.
- **Reaching definitions** (`extents.Program`): forward `Bits` in rounds over the facts' graph,
  each exit reaching the entries through memory only, an edge where a branch finds a register
  zero refined to a literal zero; `inductions` read them.
- **Types** (`extents.Flow.types`): backward `Tags` over the value flow, in `lifo`.
- **Stored first** (`cgen.stored_first`): forward `MustSet` over each function's `of_ir`,
  callees by their summaries, recomputed only where a callee's summary changed.

## Memory

Run facts reach an analysis only through a memory oracle: `CodeOnly(consts, volatile)` knows
the code's constant bytes and the bytes it follows (none of the stack page or the volatile
ranges); `Facts(P)` adds the value flow, per memory operand the bytes it holds in the runs and
per indexed load a row of its entries' bytes per index (`operand_values`). `check(ranges,
observed)` lists the sites a run indexes outside their code range.

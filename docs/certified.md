# Run facts

For a certified translation, supply run facts and the states they cover in
[`cgen.Translation`](cgen.md). The entries are the routines called after
initialization. The optional prologue replays the initial state's I/O.
This example opts into [periodic entry calls](cgen.md#periodic-entry-calls)
for a player that carries state between ticks.

```python
from deity_informant import cgen

inputs = cgen.Translation(states=states, prologue="init", proof=facts, iterator=True)
c, header, info = cgen.translate(image, entries, volatile, translation=inputs)
```

The lower-level `cgen.lift` takes `proof` and `states` directly and returns a
`Program` and native statistics. The caller obtains the proof from deity-informant-evidence.
The optional positional `facts` argument of `translate` supplies computed-jump
targets only.

## What is given

`proof` is one `deity_informant_evidence.facts.Facts`
([facts](https://github.com/anarkiwi/deity-informant-evidence/blob/main/docs/facts.md)): the union of
`deity_informant_evidence.runfacts.certify` over the played entries from every start state of the song set,
each certified from init's runs (`deity_informant_evidence.provenance.starts`). Its `states` hold each start
state's own accesses, in order. The lift checks that the number of states
agrees with the proof. The caller is responsible for the proof's scope.
For example, `certify(..., calls=N)` covers the specified call count. Inspect
`facts.summary()` for the producer's records.

Pass [`deity_informant_evidence.synth.Synthesized`](https://github.com/anarkiwi/deity-informant-evidence/blob/main/docs/synth.md)
as `Translation.synthetic` to add paths at the frontier. The joined facts
(`synth.join`) determine which instructions, transfers and accesses to lift.
Table detection uses the original certified facts. Initial memory comes
from the supplied states.

## Consumers

Group the songs and declared variants of one player into a song set.
Lift each player separately with its own set of facts. See the
[consumer’s player guide](https://github.com/anarkiwi/gravity-inversion/blob/main/docs/players.md).

Use the union of the certified runs over all start states of one program.
The generator verifies a common executable body and emits initialized data
for each state under `info["headers"]`. It raises `ValueError` if the states
require different executable bodies. See [Song data](#song-data).

For a lifted load or store, `optimizer.Module.certified` intersects each
copy's addresses for that instruction and direction with its address
interval. These sets guide optimization. The MLIR lowering groups
intersecting address sets, including transitive overlaps, so direct and
indexed uses of the same bytes see each other's stores. It uses the joined
bus facts before any extent clipping, retaining certified accesses across
declared boundaries. An isolated constant-stride field can use packed
indices. For immutable data covered by per-state accesses, the common
executable can subtract an origin supplied by the selected state. This
keeps only the widest required window in each header, with shorter
windows padded. See [storage metadata](cgen.md#calling-the-code)
for the mapping between elements and logical addresses.

The native lift (`crates/di-lift`, `certified.rs`) bounds the data accesses by the same
addresses, where the entry SP is
declared and memory is not banked:

- a store's addresses decide the bytes it may write, so what is a code cell and what is
  constant; a store none of whose addresses is constant code has no `codechk`, and code the
  runs do store to is checked where it runs (`opcode`);
- a store through a pointer or a patched operand with a volatile or stack address among its
  addresses takes that page as meant: no zone check;
- an opcode byte the runs store has the opcodes they fetch there as its variants, any other
  a deopt; where the facts give stack `heights` (deity-informant-evidence's length mode), an instruction is
  planned at each height it ran at, and a stack no plan bounds lies above the lowest;
- an access through a pointer or a patched operand has its addresses as its address set, and
  is served by the data block where that holds them all: it has no `zone` check;
- a load through a pointer has the addresses its data access takes (the facts' `slots`), which
  may be the pointer's own bytes, as its addresses;
- a plain indexed access has the hull of its addresses as its interval;
- a class copy that never ran traps before its access, which needs no check; an instruction
  that ran with no addresses keeps its static ones.

A byte the start states of the set differ in is a variable of the lift, whatever the runs
store, but for one the runs only execute (*Start states of different code*). What a song
outside the set reads is no bound on it: a song whose runs leave these addresses belongs in
the set.

The lift promotes a certified scratch byte to SSA when every path through an
entry stores the byte before reading it. The analysis in
`cgen.scratch.stored_on_entry` propagates reads before stores and stores guaranteed
on return from each callee to its callers. Instruction bytes and caller-visible
live ranges stay in memory. Dynamic accesses also keep their possible targets in
memory. For `(zp),Y`, separate bus slots can prove that every folded copy reads
the same fixed pointer. Both halves can then travel together through parameters
and results if neither byte is also a data target.

## Song data

`info["song_data"]` lists inclusive address ranges from
`deity_informant_evidence.facts.song_data`. The start states supply the initialized bytes.
`info["paths"]` records the executed addresses and transfers used to lift code.

- **Unobserved paths.** Reaching an instruction outside the joined paths
  takes an `unrun` exit. Computed jumps outside the known targets take
  an `ind` exit.
- **Unreachable sides.** When synthetic analysis proves that a branch side
  is unreachable, the lift takes the other arm directly. Inspect
  `info["unreachable"]` for the branch, target and reason. To generate
  synthetic facts from the detected table layout, pass a callable accepting
  that layout as `Translation.synthetic`.
- **Stores reached only by synthetic calls.** These can appear in
  `info["paths"]` even when the proof gives no store address. If no executed
  copy of the instruction supplies that evidence, the lift takes an
  `unrun` exit at the store. Copies that fold into a common function share
  the facts of the executed members.
- **Table boundaries describe the proof.** `Translation.tables` accepts a
  [deity-informant-memory declaration](https://github.com/anarkiwi/deity-informant-memory/blob/main/docs/extents.md).
  The default detects extents. `deity_informant_memory.extents.NONE` disables detection.
  To inspect the objects and accesses past their boundaries, use
  `program.extents.objects` and `program.extents.overruns()` when a layout is
  present. For example, a store past a declared table can change the byte
  read by a neighboring table. The replay harness checks that result against
  the original program. See [declared table tests](../tests/test_declared.py)
  and [extent tests](../tests/test_extents.py).

## What did not run

With `proof`, `cgen.lift` lifts the instructions the certified runs executed along the
transfers they record (`wholeprog.lift`'s `ran` and `ran_edges`); any other instruction the
code reaches is a deopt, and a computed transfer keeps the targets the runs took. With
`synthetic`, the runs are the song set's joined with the synthetic ones.

Copies the lift folds into one instance function share their facts: an access of a class takes
the addresses of every copy that ran. A side one copy never takes (an unreachable arm of its branch, and
the straight-line code from it in step with a copy that runs it) is that copy's constant code
of the class, so copies whose unreachable sides differ fold as one function; the arm is dropped
only where every copy holding the branch finds it unreachable.

### Computed transfers

A `JMP (ind)`, a `JMP`/`JSR`/branch whose operand is a code cell, an `RTS`/`RTI` through a
pushed address and a `BRK` take their targets from, in order:

- **the code** ([Computed jumps](wholeprog.md#static-proofs)), where it gives them and every
  target the runs took is among them. The set is not widened: its targets no run reached are
  deopts, and where none is left out the transfer needs no deopt;
- **the runs**, where the code leaves the transfer open, or gives a set the runs refute (a
  table the runs read past its extent): exactly the targets they took, any other a deopt
  (`ind`). The image's operand is a target only where the runs took it. The refuted set's
  table and index guards are dropped with it.

An `RTS`/`RTI` is a return unless the code pushes an address there it cannot resolve, or
the runs take it anywhere but to the return site of a call the lift or the runs make (the lift
leaves out code past a store only synthetic runs make).

### Start states of different code

Start states may hold different code at one address (overlays init copies there), and the run
facts record the transfers and accesses of every state's runs together. `steps::Steps` tells
them apart by each state's own bytes, where no store of the state's own runs (`Facts.states`)
writes them:

- from the entries, a state's runs follow the recorded transfers that the instruction the
  state holds can make. One that can make none, leads only to such, or whose loads and stores
  are not among the state's recorded ones did not run in the state. A return goes past a call
  the state holds, where that reaches all its accesses, or leaves the entry;
- an instruction start is decoded only as the opcodes the states that reach it hold, each with
  its own transfers and its own addresses;
- the value analysis keeps with each state of the machine the start states it may be in, and
  carries it only to instructions one of them runs, so no path passes from one state's code
  into another's;
- a recorded transfer that no state's bytes make is taken to be any state's;
- a byte the states differ in that the runs only execute, no access of any run takes and every
  state that executes it holds one value of, is a constant of that value (`Program.ran_code`):
  what the other states hold there is no code of theirs and nothing reads it.

A `JMP (ind)` whose operand bytes are cells reads its pointer at the words those bytes make
(`Graph::vectors`): the ones the states that ran it hold there, else every pair of values of
the operand cells, a closed one's its set, another's those the runs fetched (`Facts.fetches`).
They bound its two reads, which the facts do not record, and a state's header holds them.

# Run facts

`cgen.translate(..., proof=facts)` (and `cgen.lift`) takes the certified facts of what every
run of the translation does, and the C generator reads them in place of the static analysis
where they answer the same question. The lifter proves and runs nothing itself, and produces
and merges no facts: the facts, their union and their join are awhbitahl's.

## What is given

`proof` is one `awhbitahl.facts.Facts`
([facts](https://github.com/anarkiwi/awhbitahl/blob/main/docs/facts.md)): the union of
`awhbitahl.runfacts.certify` over the played entries from every start state of the song set,
each certified from init's runs (`awhbitahl.provenance.starts`). Its `states` hold each start
state's own accesses, in order, from which its header's layout comes
([cgen](cgen.md#data-objects)). The lift refuses facts of another number of states than it
starts from. Whether the facts cover every run is not checked: that is awhbitahl's proof.
Facts of the tune's length only (awhbitahl's length mode, `certify(..., calls=N)`) are
the same `Facts`; the lift takes them as given.
`info["certified"]` reports the facts' summary and the producer's records
(`Facts.summary`).

`synthetic` is the `awhbitahl.synth.Synthesized` of play's frontier
([synth](https://github.com/anarkiwi/awhbitahl/blob/main/docs/synth.md)). Its facts are
joined to the proof's (`synth.join`) for the code's paths only: the instructions, edges and
accesses the lift takes as run. Sizes, extents, mirrors, song data and headers stay the song
set's, byte for byte. A side it finds unreachable folds: its branch goes to the other arm, no
deopt (`info["unreachable"]`, each side's branch, target and reason). A side it closes is code;
any other side no run takes is a deopt.

## Consumers

A song set is the songs of one player. Songs whose runs are of different players are for the
caller to lift apart, each player with the facts of its own songs (gravity-inversion's
[players](https://github.com/anarkiwi/gravity-inversion/blob/main/docs/players.md)); a byte init
sets by the song in one player's code is a variable of the lift.

The facts are of one program's runs over its song set: the union of the certified runs of
every start state of the set, every song and every variant's songs. The `.c` is the set's:
one `.c` serves every song of the set, and only their `.h` differs (see
[Song data](#song-data)). The facts are the lift's proof: the instructions they show ran
and the transfers they record are the code, and they size the `.h` (extents, lengths,
packing, placement and the overrun bounds).

The C generator (`printer.Module.proven_set`) gives an access the addresses its instructions
(every copy's) take, of its kind, met with its address interval, kept to its table's proven
extent ([extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md): it holds every byte the runs store, and a store past a declared table is none; a read past it reads the table's
overrun entries, those of its addresses no promoted cell holds).
Where an access has them:

- the cells it touches, which promotion classifies, are its addresses, not the hull of its
  static interval, those of an I/O call that may reach memory alike
  (`printer.Module.certified`); an access through a patched operand they keep at one cell is that cell's
  ([cgen](cgen.md#state)); a clamped access (below) with no extent touches its code reach;
- in an instance function, a data byte its copies reach one each is a field over the copies
  ([cgen](cgen.md#state), *Per-copy data*);
- its data block object (`O<b>_<j>`, one per read site) has the extent its addresses give.

The native lift (`crates/di-lift`, `certified.rs`) bounds the data accesses by the same
addresses, where the entry SP is
declared and memory is not banked:

- a store's addresses decide the bytes it may write, so what is a code cell and what is
  constant; a store none of whose addresses is constant code has no `codechk`, and code the
  runs do store to is checked where it runs (`opcode`);
- a store through a pointer or a patched operand with a volatile or stack address among its
  addresses takes that page as meant: no zone check;
- an opcode byte the runs store has the opcodes they fetch there as its variants, any other
  a deopt; where the facts give stack `heights` (awhbitahl's length mode), an instruction is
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

For recursive call groups, the storage planner compares the number of internal
call edges with the number of direct accesses to each scratch byte. When the
edges outnumber the accesses and a writer in the group reaches a separate
reader, the planner considers shared storage. Pointer pairs stay together in
SSA. Directly addressed scalars chosen for sharing live in an automatic
`struct cgen_scratch` at the public entry. Only helpers reaching those scalars
receive a pointer to it. The inventory records these addresses in
`frame_scratch` separately from `ssa_scratch` and mutable globals.

## Song data

A different song of the set may change only extents, sizes, packing and placement, which the
`.h` names; the `.c` is decided by the code the union of the set's runs takes:

- **What no run took is a deopt.** A branch arm, a computed jump's target, a copy's
  instruction or a function no run of the set reached is a deopt (kind `unrun`; a computed
  jump's other targets `ind`), its bytes constant code (the instructions cloudchaymber's
  `frontier` decodes past the sides no run takes, but for a byte some access takes or the
  start states differ in; no data block run holds them): a set holding a song that takes it keeps its code. A store past a declared table's extent doing nothing is a separate mechanism
  ([extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md)).
- **What no path can take is dropped.** A side the synthetic facts find unreachable
  (`Synthesized.sides`, outcome `unreachable`) is no deopt: the branch goes to its other arm
  (`info["unreachable"]`). A side they close is code; any other side stays a deopt. The
  paths the lift takes, the song set's facts joined with the synthetic ones, are
  `info["paths"]` (`executed`, `edges`). `synthetic` may be a callable of the song set's
  table layout (the lift along the proof's runs alone), as awhbitahl's synth takes darc-cyty's
  bounds from it.
- **A store only synthetic runs make is unrun.** The join proves no address of a store only
  synthetic calls make (awhbitahl's `synth.unproven`). Where the joined facts prove the store's
  instruction at no address and the song set runs no copy of it (`unproven` and `proving` of the
  lift), it is lowered as unrun: a path to it is a deopt, and it makes no byte a variable or a
  mirror.
  Its instruction stays among `info["paths"]`. A copy of an instruction the song set runs is
  its class's, and the fold lowers it as that instruction. The copies are sought with such a
  store writing the byte its instruction names, so an operand that only it patches is a
  variable in its copy as in the one the song set runs; one at an address the code computes
  writes nothing until a class proves it.
- **Objects are the code's.** An indexed access at a constant base plus a byte index is a
  view of the region or held span its code reach lies in, `array<n>` where some store takes
  that base, else `table<n>`, numbered by first use in the code. Its clamp is the facts': an
  access is clamped (`printer.Module.clamped`) where darc-cyty's layout finds some copy of its
  instruction an overrun (`Layout.overruns`: its certified runs take bytes outside the ones
  it indexes); the code's
  [index ranges](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md#index-ranges) check the facts; a store's bound is the `.h`'s
  `<name>_END`, the extent where the facts give one, else the certified reach. A
  read is plain, its view as long as its proven reach (the `.h`'s `_LEN`), and a promoted
  cell a view read's certified runs read is mirrored into the view at its every store, as
  darc-cyty's mirrors decide ([cells](https://github.com/anarkiwi/darc-cyty/blob/main/docs/cells.md),
  [cgen](cgen.md#table-extents)). A data block is one object per read site in
  code order, each read by a 16-bit offset, whatever packing saves. Device names come from
  the lift's address sets, and regions from the accesses of the code: a table object the
  facts prove adds no region bytes of its own.
- **No song byte is folded.** A byte the certified runs store is never held constant,
  whatever one value every start state leaves it; a patched operand stays the word the
  program stores there; the records made fields are those the facts prove.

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

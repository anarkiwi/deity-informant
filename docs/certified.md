# Run facts

`cgen.translate(..., proof=facts)` (and `cgen.lift`) takes from the caller what every run of
the translation does, and the C generator reads those facts in place of the static analysis
where they answer the same question. The lifter proves and runs nothing itself: the facts are
the caller's claim, which it checks against the code before using them.

## What is given

`deity_informant.cgen.facts.Facts` holds:

- `accesses`: `(pc, store) -> addresses`, each instruction's data accesses;
- `executed`: the instructions that run, and `edges`: `(pc, next)` of consecutive instructions
  within a call;
- `states`: each start state's own accesses, in order, from which its header's layout comes
  ([cgen](cgen.md#data-objects));
- `proven`, `certificates` and `assumed`: how the caller proved them, as it reports them;
- `slots`: `(pc, store, i) -> addresses` per access `i` of an instruction, and `bases`:
  `(pc, store, i) -> (base, index)` pairs each was formed from (the pointer word and `Y` of a
  `(zp),Y`, the operand and register of an indexed access); `state_slots` and `state_bases`
  each start state's own, in order;
- `cells`: `addr -> values`, every value each data byte the runs store held (its start value
  included), of the bytes whose values the proof bounds, an instruction byte a load reads
  among them; `fetches`: `addr -> values`, every
  value each instruction byte the runs store held when an instruction fetched it as its opcode
  or an operand, of the bytes the proof bounds; and `scratch`: the bytes every run stores before
  it loads them.

Facts an older version pickled load with the fields it lacked at their defaults.

`|` joins two (the states elementwise, `state_slots` and `state_bases` as `states`; a byte
stays scratch where each side holds it scratch or never accesses it). A code
state (`code_states`) comes with its own facts, `(image, facts)`: what the entries do from it,
joined with the start states'. `info["certified"]` reports the counts and the caller's records;
`info["code_states"]` the code states and the instructions and edges they add.

## What is checked

`facts.check` decodes each instruction the facts name in the start states and raises
`ValueError`, naming it, where:

- an access's instruction never runs;
- its instruction does not load (or store): a load is any memory mode (its dummy reads
  included), a pull or a return; a store a store, a read-modify-write or a push;
- an address lies where its mode cannot reach: a fixed operand only there, an `abs,X`/`abs,Y`
  within a byte past it, a zero-page index on page 0, the stack instructions on page 1;
- an edge leaves an instruction that its bytes fix (not a return, `BRK` or `JMP (ind)`) other
  than to its successors;
- two executed instructions overlap and an edge of the facts reaches only one (a run starting
  inside another instruction; a skip over its bytes, which edges reach both, is code);
- a slot's addresses are not among its instruction's accesses, or its place is past the
  accesses its instruction makes; a base has no slot, is of an instruction whose mode forms
  none, or does not form the slot's addresses with its index (an `abs,X`/`abs,Y` or zero-page
  indexed base is the operand); the states' own slots or bases do not join to them;
- a fetch is of a byte no executed instruction holds or no store writes, a data cell of a byte
  an executed instruction holds or no store writes, or a scratch byte is not both loaded and
  stored.

An instruction whose bytes an access of the facts stores, or that differ between the states, is
self-modified code: it is taken as given, and may overlap another. The lift also refuses facts
of another number of states than it starts from, states whose accesses together are not the
accesses given, and a code state without facts. Whether the facts cover every run is not
checked: that is the caller's proof. `proof` needs `overrun="trap"`: the facts are the
machine's runs, which the zero rule's reads leave.

## Producing them

`deity_informant.runfacts` produces the facts the tests and the tools use, as `Facts` over
awhbitahl's (`awhbitahl.runfacts.certify` and `observe`)
(`python -m deity_informant.runfacts` prints their summary or writes the start states):

- the start states are init's runs once per value of `A` (`awhbitahl.provenance.starts`,
  [provenance](https://github.com/anarkiwi/awhbitahl/blob/main/docs/provenance.md));
- `certify` proves an entry called again and again with `A = 0` from each:
  `awhbitahl.certificate.certify` gives a certificate (the feed locations, their
  preperiod and period, and every access and edge of the calls up to the feed's repeat), and
  `verify` replays it from the certificate alone and checks that the feed repeats (each
  location on the bits of its mask, where the certificate masks it: a counter read only as
  `AND #$07` repeats every 8 calls), that every call is tainted, and that nothing outside the
  feed set, nor a bit outside a mask, taints an address, a control transfer or the feed set. `valued` then replays the certificate's calls once each
  for the rest, with the stages of `awhbitahl.facts`: the slots and bases
  (`slot_values`, an instruction whose slots do not join to its certified accesses left out of
  every state's); the values each instruction byte a store may write held when fetched
  (`cell_values`: a byte every fetch of which forms an address or a transfer, or that lies in
  the feed, is bound; any other is left out); the bytes no call loads before storing
  (`scratch`); and the values each data byte of the feed that a store writes held
  (`data_values`, observed in the same native pass as the fetched cells and the pairs, which
  runs the census the slots and scratch share; a masked byte holds every value that agrees
  with one of them on its mask). The feed repeats from the certificate's last call and
  nothing outside it steers it, so its bytes hold no value the calls do not; a data byte
  outside the feed is
  left out of `cells`. Each certificate's record
  counts what it bounds and names what it leaves open;
- `observe` runs an entry from a code state a given number of calls (`CODE_CALLS`) and gives
  what it is seen to do;
- `proven` does all three for a translation.

`runfacts.Unproven` is raised, with no fallback to an unverified run, when `certify` finds no
cover point within `LIMIT` calls, a call does not return, the verdict is not ok or leans on an
excluded location, or an entry loads a volatile address; a code state's failure names it.
`runfacts.ASSUMED` lists what the certified facts rest on beside the checks: the native core
is the machine, the periodic entry has no input and is called with `A = 0`, and each start state is
the one init leaves.

## Consumers

The facts are of one program's runs over its song set: the union of the certified runs of
every start state of the set, every song and every variant's songs. The `.c` is the set's:
one `.c` serves every song of the set, and only their `.h` differs (see
[Song data](#song-data)). The facts are the lift's proof: the instructions they show ran
and the transfers they record are the code, and they size the `.h` (extents, lengths,
packing, placement and the overrun bounds).

The C generator (`printer.Module.proven_set`) gives an access the addresses its instructions
(every copy's) take, of its kind, met with its address interval, kept to its table's proven
extent ([extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md): a store past it is none; a read past it reads the table's
overrun entries, those of its addresses no promoted cell holds).
Where an access has them:

- the cells it touches, which promotion classifies, are its addresses, not the hull of its
  static interval; a clamped access (below) with no extent touches its code reach;
- in an instance function, a data byte its copies reach one each is a field over the copies
  ([cgen](cgen.md#state), *Per-copy data*);
- its data block object (`O<b>_<j>`, one per read site) has the extent its addresses give.

An object check whose instructions never run, or whose addresses past the zero page all lie
in the check's object, or a check where a pair's pointer is defined whose every `(zp),Y`
load through the pair reads through a pointer inside it (`Facts.bases`), prints no check and
leaves `info["unbounded"]`; `info["traced_bounds"]` lists those instructions. What a song
outside the set reads is no bound on it: a song whose runs leave such an object belongs in
the set.

A scratch byte lives in no memory (`cgen.scratch_bytes`) where the code alone shows it:
every path through each entry, callees followed, stores it at a constant address before any
load there (`cgen.stored_first`; an entry's pointer window checks load no byte, and a byte
such a check of an entry reads lives in memory), it is no instruction byte, and every access
the facts have reach it takes it at a constant address (the pointer bytes of a `(zp),Y`
outside an instance function count as such). Its loads and stores are a register of the
functions, which pass it as they pass `A`, `X` and `Y`, so it is an SSA value of each
function, a parameter or result where a call carries it, and no global.

## Song data

A different song of the set may change only extents, sizes, packing and placement, which the
`.h` names; the `.c` is decided by the code the union of the set's runs takes:

- **What no run took is a deopt.** A branch arm, a computed jump's target, a copy's
  instruction or a function no run of the set reached is a deopt (kind `unrun`; a computed
  jump's other targets `ind`), its bytes constant code: a set holding a song that takes it
  keeps its code. A store past its table's extent doing nothing is a separate mechanism
  ([extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md)).
- **What no path can take is dropped.** A branch arm no run took whose flag the code fixes,
  every byte of the code and every byte init stores that no run of the set stores holding
  its value in some start state of the set
  ([frontier](https://github.com/anarkiwi/cloudchaymber/blob/main/docs/frontier.md), a load
  through an index reading the bytes its index reaches), is no deopt: the branch goes to its
  other arm (`info["infeasible"]`, each side's branch, target and the flag's value). Where
  the tested bits differ between start states, or come from song data, the flag is open and
  the arm stays a deopt.
- **Objects are the code's.** An indexed access at a constant base plus a byte index is a
  view of the region or held span its code reach lies in, `array<n>` where some store takes
  that base, else `table<n>`, numbered by first use in the code. Its clamp is the facts': an
  access is clamped (`printer.Module.clamped`) where the index some copy of its instruction
  takes over the certified runs reaches past its table object's extent or the next base an
  absolute instruction of the code names (consecutive bases, or bases within the index's
  stride, are fields of one record); the code's
  [index ranges](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md#index-ranges) check the facts; a store's bound is the `.h`'s
  `<name>_END`, the extent where the facts give one, else the certified reach. A
  read is plain, its view as long as its proven reach (the `.h`'s `_LEN`), and a promoted
  cell some clamped read's certified reach holds is mirrored into the view at its every store
  ([cgen](cgen.md#table-extents)). A data block is one object per read site in
  code order, each read by a 16-bit offset, whatever packing saves. Device names come from
  the lift's address sets, and regions from the accesses of the code: a table object the
  facts prove adds no region bytes of its own.
- **No song byte is folded.** A byte the certified runs store is never held constant,
  whatever one value every start state leaves it; a patched operand stays the word the
  program stores there; the records promotion divides are those the facts prove.

## What did not run

With `proof`, `cgen.lift` lifts the instructions the certified runs executed along the
transfers they record (`wholeprog.lift`'s `ran` and `ran_edges`); any other instruction the
code reaches is a deopt, and a computed transfer keeps the targets the runs took.
`translate(..., uncut=True)` also discovers the program without the facts and takes the
never-run code, the joins and the class copies from it, a check of the cut discovery.

Copies the lift folds into one instance function share their facts: an access of a class takes
the addresses of every copy that ran.

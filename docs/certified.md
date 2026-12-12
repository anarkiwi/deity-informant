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
  included), of the bytes whose values the proof bounds; `fetches`: `addr -> values`, every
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

`deity_informant.runfacts` produces the facts the tests and the tools use
(`python -m deity_informant.runfacts` prints their summary or writes the start states):

- `starts` runs init (`deity_informant.initruns.run`) once per value of `A` for the start states;
- `certify` proves an entry called again and again with `A = 0` from each:
  `jennings.coverage.certificate.certify` gives a certificate (the feed locations, their
  preperiod and period, and every access and edge of the calls up to the feed's repeat), and
  `verify` replays it from the certificate alone and checks that the feed repeats byte for
  byte, that every call is tainted, and that nothing outside the feed set taints an address, a
  control transfer or the feed set. `valued` then replays the certificate's calls once each
  for the rest, with the stages of `jennings.coverage.facts`: the slots and bases
  (`slot_values`, an instruction whose slots do not join to its certified accesses left out of
  every state's); the values each instruction byte a store may write held when fetched
  (`cell_values`: a byte every fetch of which forms an address or a transfer, or that lies in
  the feed, is bound; any other is left out); the bytes no call loads before storing
  (`scratch`); and the values each data byte of the feed that a store writes held
  (`data_values`, jennings' native observer of the values written, its census shared with the
  slots' and scratch's). The feed repeats from the certificate's last call and nothing outside
  it steers it, so its bytes hold no value the calls do not; a data byte outside the feed is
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

The C generator (`printer.Module.proven_set`) gives an access the addresses its instructions
(every copy's) take, of its kind, met with its address interval, kept to its table's proven
extent ([extents](extents.md): a read past it takes the last valid entry, a store past it none).
Where an access has them:

- an object check whose instructions never run, or whose addresses past the zero page all lie
  in the check's object, prints no check and leaves `info["unbounded"]`;
  `info["traced_bounds"]` lists those instructions ([cgen](cgen.md#certified-facts));
- the cells it touches, which promotion classifies, are its addresses, not the hull of its
  static interval;
- it reaches the one region or held span its addresses lie in unchecked;
- inside a data object its instructions' bases name (`bases`: an operand and its index's
  values), it reads or writes the object by name, `array<n>[x]`, an address the code computes
  (a patched operand plus its index) less the object's origin, `array<n>_ORG`
  ([cgen](cgen.md#data-objects));
- in an instance function, a data byte its copies reach one each is a field over the copies
  ([cgen](cgen.md#state), *Per-copy data*).

A scratch byte (`scratch`) outside the instructions run, which every access of the lifted
functions the facts have reach it takes at a constant address (the pointer bytes of a
`(zp),Y` outside an instance function count as such), and that no check an entry makes before
its first instruction reads (an entry's pointer window check reads the pair from memory), lives
in no memory (`cgen.scratch_bytes`): its loads and stores are a register of the functions, which pass it as
they pass `A`, `X` and `Y`, so it is an SSA value of each function, a parameter or result
where a call carries it, and no global. Its value is not kept in memory between calls, which
no run reads.

A data byte the facts bound to one value (`cells`) is that value (`cgen.constant_bytes`): an
access taking it at a constant address reads the value and its store is none, and so is every
byte access at another address whose instruction (every copy's) the facts have take only such
bytes, a load reading their one value. Joined facts keep a byte's values only where the other
side bounds it too or never reads it.

The lift takes each access's proven addresses from `accesses` too: the addresses an
instruction's site gives, kept to the part its access's own interval holds (an `LDA (zp),Y`'s
pointer bytes apart from its data), bound that access as the lift's own proof does. So its
objects, regions, checks and record families follow the facts: a record family whose element
is a division of the index the code holds (`(w - base) / k`) is promoted as fields where the
facts prove every index lies in it, and an object the facts keep a read inside needs no check.

The facts are those of the given states: two sets of states of one program can lift to different `.c`
where their runs differ.

## What did not run

With `proof`, `cgen.lift` lifts only what the facts show ran (`executed`, `edges`, every start
state's and code state's). An instruction no run reached is a one-byte stop with no access and
no successor, its bytes kept the program's code. Each path into it, and each branch arm no
recorded transfer takes (a branch taken one way only), leaves by its own trap of kind `unrun`:
`trap_info[k]` has `pc`, the instruction not run, and `from`, the instruction left
([cgen](cgen.md#trap-metadata)). The value sets, regions, objects and checks are those of the
code that ran. The code past it that the lift without the facts reaches stays the program's
constant code too (`Program.unran`), so no data block, region or table holds it. An arm no
run takes is a noreturn exit, not a change to the code's shape: the functions are those the
lift without the facts plans (its calls and shared tails, where they ran), each keeps the call
sites it has there (`sites` of a lifted function), so one whose other caller never ran is still
not inlined, and a transfer the code makes into an instruction that no run took still joins
there, so a value read before the join is read again after it, as without the facts. Without
`proof`, every reached instruction is lifted. A computed transfer (a jump through a table or a
pushed address) keeps only the targets the code gives that ran: any other leaves through the
transfer's one trap (`ind`) in place of a case per target that never ran. Copies of a class
pair their transfers' kept table entries slot by slot, so they still fold where every copy
keeps the same slots, and the instance still switches on the index.

Copies the lift folds into one instance function share their facts. An instruction of a class
counts as run where the same instruction of any copy ran, and an arm of the instance function
is taken where any copy took it. `info["class_run"]` lists `[pc, copy]` for each instruction
kept only because another copy ran it, the facts a run of that copy would add; with complete
facts it is empty. `info["class_arms"]` lists `[branch, copy, target]` for each instance branch
arm that copy's own run never took though another copy's did: the arm a run of that copy would
have to take.

Where an access of such a class forms its address (an indexed or indirect access) and every
copy that ran has the facts' addresses for it, each copy that never ran traps (`unrun`, at its
own instruction) before it: the instance function tests its copy index there, and the copy
lifted on its own is the trap. The copies keep the checks they share, so they still fold, and
the copy no run made makes no access, so none of its checks is an unbounded access.

# The stack

The libraries that lift a 6502 program, usually a C64 SID playroutine, to C, and how they
connect. This is the only description of the stack. Other repos link here and do not repeat it.

## Terms

| Term | Meaning | Owner |
|---|---|---|
| disassembly | Instructions, byte classes and labels of an image, rendered as text or as ACME source that reassembles to the same bytes | dejennings |
| memory map | The machine's hardware address map: chip windows, CPU port, banking, vectors | vagrant-moses (`memmap`, `bus`) |
| memory model | The program's memory objects: tables, extents, records, words, pointers, overrun entries, mirrors | darc-cyty |
| record table | A table whose entries are records of fields | darc-cyty |
| call records | A machine's per-call registers, I/O and RAM, which the lift is replayed against | deity-informant (`records`) |
| observed facts | What one run is seen to do. Diagnostic only, never a proof | awhbitahl (`trace`: the type, and host-driven runs); vagrant-moses (`freerun`: C64 runs) |
| certified facts | Exact facts over a routine's whole orbit from one start state, proven by a verified certificate: one type, `facts.Facts` | awhbitahl (`runfacts.certify`, `facts`) |
| synthetic facts | Certified facts of runs from synthesized states that reach code the song set leaves unrun | awhbitahl (`synth`) |
| song set | The start states the lift serves: init's state for every song of the program, plus every variant the consumer declares | the consumer chooses it; awhbitahl `provenance` computes it |
| variant | A program image of the same player with other song data, declared by the consumer, with its own header | the consumer |
| song data | The bytes play reads, minus those it may write, minus those it executes | awhbitahl (`facts.song_data`) |
| frontier | The branch sides and code that no certified run takes | cloudchaymber (`frontier`) |
| unreachable | A branch side the code itself never takes, whatever any byte holds (*Unreachable code*) | cloudchaymber (`frontier`) |

## Layers

Dependencies point one way. Each library depends only on the libraries above it in this table:

| Library | Job | Owns | Never |
|---|---|---|---|
| cloudchaymber | What code means without running it | `isa`, `opcodes`, `alu` (the only opcode tables, modes, lengths, cycles, P-Code templates, NMOS ALU, instruction walker); `flow` (roles, dependences, bit rules, lattices, graphs, solver, memory oracles); `ranges`, `vsa`, `masks`, `strided`; `frontier` (unrun code, unreachable sides); `vm` (the reference interpreter of the semantics); `sleigh` | Producing facts from runs; holding any copy of run facts beyond its oracle inputs |
| jennings | Executing code natively, deciding nothing | the native NMOS 6510 core, bus, banked `NativeMemory`, the device C ABI (`machine`), assembler, ACME, the py65 surface | ISA tables of its own; analysis; disassembly; machine-specific knowledge |
| dejennings | Presenting code without running it | linear sweep, the recursive-descent driver (over cloudchaymber's successors, resolution and unreachable sides), byte classes, CPU-port banking and hardware names (from vagrant-moses' memory map), labels and symbol files, cross references, text, ACME source and its round trip through jennings' assembler, the py65-compatible instruction text, loaders of PRG, VICE snapshot, dump and raw images, the disassembling CLI | Deciding successors, computed targets or unreachable sides itself; importing awhbitahl or darc-cyty (run facts and extents enter as plain data); C |
| awhbitahl | What running proves | `trace` (observation), `provenance` (init's runs, start states, byte provenance), `memo`, `orbit`, `runfacts`, `certificate`, `components`, `segments`, `compose`, `facts` (the facts types, their union over the song set, footprint, song data), `synth`, run taint, `coverage` (maps, the coverage.py plugin and sidecars; coverage listings are presentation and live in the consumer, jennings-handler) | Static analysis over code; memory objects; C; any one machine's hardware |
| darc-cyty | What the program's memory is | `extents` (tables, extents and their proofs, records, index families, overrun entries by kind), mirror decisions, external memory assertions and their contradictions; layout recovery (words, pointers, address tables) | Running code; static analysis over code beyond its use of cloudchaymber; storage choices in C; emitting C |
| wayward-eagle | Making C readable without machine knowledge | `c` (load, rewrites, `reduce_function`, printer, `format_c`), `census`, the `wayward-census` budget adapter | Any 6502, machine or facts knowledge |
| deity-informant | Turning facts and the memory model into C | `wholeprog` and `crates/` (IR, native lift, value analysis of the lifted program, deopts), `cgen` (storage, regions and packing, structuring, printing, emitting mirrors, the harness), `devices` (the device-model type), `records`, `sleigh` (the SMC overlay), `smc` (the lifter's SMC scenario corpus) | Producing or merging facts; deciding extents, overruns or mirrors; opcode facts or analyses of plain 6502 code; re-exporting another library |

Beside the layers:

| Library | Job | Position |
|---|---|---|
| vagrant-moses | The C64 machine: memory map, bus, ROMs, chips, cycle-exact machine, volatile ranges; observing a program, snapshot or tune running free on it (`freerun`) | Platform. Its core depends on jennings only, and dejennings depends on that core. Only its `freerun` extra depends on awhbitahl, whose `trace.Facts` it fills; awhbitahl never depends on vagrant-moses. |
| levytayshun | The C64 host of the lifter and the C64 layer of 6502 → C: the C64 device model, machine description, oracle, call and frame checks, SMC scenarios | Consumer of vagrant-moses' core, deity-informant and awhbitahl. Its dev extra pins deity-informant exactly, because its trap tests' expectations change between releases. |
| pypsid | SID files: PSID/RSID headers v1-v5, parse and write | Leaf library with no stack dependencies. Consumers read `.sid` through it. |
| pysidtracker | Tracker formats and SID-specific tooling | Consumer of jennings, cloudchaymber, awhbitahl, vagrant-moses and pypsid |
| jennings-handler | The C64 reverse-engineering app: loads any C64 file (PRG, VICE snapshot, `.sid`, disk and tape images, archives), runs it for facts and disassembles it | Consumer that composes dejennings, pypsid, vagrant-moses, awhbitahl and darc-cyty, and only composes library calls |
| stairclymer | A 6502 superoptimiser over cloudchaymber's semantics | Consumer of cloudchaymber |
| gravity-inversion | SID playroutines lifted: song sets, variants, the table oracle, external assertions, gates | Consumer of all of the above |
| virtuous-cycles | Metric budgets that can only tighten | Generic tool with no stack knowledge. Consumers configure it. |

Inputs and outputs that cross each boundary:

| From | To | Data |
|---|---|---|
| cloudchaymber | all | opcode tables and templates, `flow.semantics.Role`, bit rules, `flow.graph.Graph`, ranges and value sets, `frontier.Frontier`, unreachable sides `{(branch, target): why}` (`frontier.unreachable`) |
| jennings | awhbitahl | `NativeMPU`/`NativeMemory`, saved states, per-access records, device hooks |
| cloudchaymber | dejennings | `flow.graph` `LEN`/`STOPS`/`successors`/`return_edges`/`instruction_bytes`, `vsa.step`, `vsa.resolve.Tables`, `frontier.unreachable` |
| jennings | dejennings | the ACME assembler (`acme.Acme`, `canonical`), symbol-file reading, the 6510 for traced calls |
| vagrant-moses | dejennings | memory map and banking, register and KERNAL names, vectors, the volatile I/O window, BASIC `SYS` lines |
| darc-cyty, consumer | dejennings | run facts as a plain-data `Oracle` (the consumer makes it of awhbitahl's plain `trace.Facts` and coverage maps), extents as plain-data `Extent`s, symbols |
| dejennings | consumers | `Listing` (instructions, byte classes, labels, rows, resolutions, unresolved transfers, pruned sides, banks), text, ACME source |
| consumer | awhbitahl | image, init and play entries, songs, declared variants, volatile ranges, device machine |
| awhbitahl | darc-cyty, deity-informant, consumers | `provenance.State` start states, one facts type `facts.Facts` and its union, `synth.Synthesized` and `synth.join` (each fact's provenance: song or synthetic), `facts.footprint`/`song_data` masks, `trace` observed facts (diagnostics) |
| awhbitahl | vagrant-moses' `freerun` extra | the `trace.Facts` type, `copies.runs` |
| consumer | darc-cyty | external assertions (`Declaration`: table layouts and any other declared memory fact) |
| darc-cyty | deity-informant | `Layout`: objects, extents with proofs, overrun entries by kind, pointers and address tables, contradictions; `Cells`: scalar cells, record-family fields, mirrors `(store pc, bytes, object, always)` |
| wayward-eagle | deity-informant, consumers | C ASTs and text; census counts |
| vagrant-moses | consumers | memory map, volatile ranges, entries, the machine for replay; from `freerun`, observed `trace.Facts`, run states and stages |
| levytayshun | consumers | the C64 device model (a deity-informant `devices.Model`), machine description, oracle, call and frame checks |
| deity-informant | consumers | `.c`, one `.h` per state of the song set, `info` (deopts, unreachable sides, extents, mirrors, checks) |

## Placing a capability

Ask in order and stop at the first yes:

1. Is it about one machine's hardware (address windows, chips, ROMs, banking, device behaviour),
   or observing a program as it runs free on that machine? Then vagrant-moses. SID files go to pypsid and tracker formats to pysidtracker; loading a container is composed in the consumer, on vagrant-moses' media.
2. Does it say what an instruction is or does (tables, P-Code, ALU, bit rules), or interpret
   that semantics as a reference? Then cloudchaymber.
3. Does it decide something about plain 6502 code without running it (control flow, decode walks, value
   sets, ranges, static need and stored bits, computed-jump targets, self-modification by value
   sets, frontier, unreachable sides)? Then cloudchaymber. Run facts may enter only as oracle
   inputs (`flow.memory`). The descent that drives these to present a listing is dejennings'
   (rule 5).
4. Does it execute code and decide nothing? Then jennings.
5. Does it present code as instructions, byte classes, labels, cross references, listings or
   source, or prove such source reassembles? Then dejennings. Per-instruction semantics,
   successor primitives, computed-target resolution and unreachable sides stay cloudchaymber's;
   dejennings drives them.
6. Does it run the program and conclude anything from the runs (observation, provenance, start
   states, orbits, certificates, composition, synthetic facts, run taint, coverage, footprint,
   song data)? Then awhbitahl.
7. Is it about the program's memory objects (tables, extents, records, words, pointers,
   overrun entries, which stores need mirrors, external assertions, layout recovery)? Then
   darc-cyty.
8. Is it a C rewrite or a C measure that needs no machine knowledge? Then wayward-eagle.
9. Does it turn facts and the memory model into IR or C (storage, deopts, structuring,
   printing, emitting decided mirrors, replaying the lift)? Then deity-informant.
   This includes interval and value-set analysis over di-lift's own program. Its instruction
   variants, certified run facts, address sets and deopt paths determine which values can
   reach each access. Opcode semantics and analyses that need only plain 6502 code and
   memory oracles belong in cloudchaymber.
10. Is it specific to a player family, a song set, a corpus, a gate or a budget? Then the
   consumer. A generic ratchet goes to virtuous-cycles.

Tie-breakers:

- **Static or dynamic.** A result that depends on running the original program is
  awhbitahl's. A computation that only reads run facts as inputs goes to cloudchaymber if it
  is over plain code, deity-informant if it needs the lifted program, or darc-cyty if it
  is over memory objects.
- **Lowest sufficient layer.** A capability goes in the lowest layer that already has all its
  inputs. One that reads a higher layer's output, such as the lifted IR, is first restated on
  lower inputs and then moved. It never moves down by importing upward.
- **Decide or emit.** The layer that decides owns the rule, and the layer that emits takes the
  decision as data. darc-cyty decides mirrors and deity-informant prints them.
  cloudchaymber proves sides unreachable, awhbitahl gives the proof's inputs, and
  deity-informant folds the sides.
- **Generic or specific.** Anything that holds for any 6502 program goes in a library. Player,
  tune or corpus knowledge stays in the consumer.
- **Tools follow capability.** A diagnostic lives in the `tools/` of the repo that owns what it
  measures. A consumer tool only composes library calls and never re-implements them.

One owner per capability. A layer that needs something a lower layer lacks adds it there. No
layer keeps a copy of another's capability or re-exports its API, and shims are never used.

## Data flow

1. The consumer gives the **song set**: the program, its songs and its declared variants.
   awhbitahl `provenance` runs init for each one and gives the start states and their
   provenance.
2. awhbitahl **certifies** play from every start state. The certified facts are exact over
   play's whole orbit: executed code, edges, accesses per site, cells, stored values, fetches
   and pointer bases. awhbitahl `facts` gives their union.
3. cloudchaymber gives the **frontier** of the union. awhbitahl **synthesizes** facts for it,
   and cloudchaymber proves the sides the code itself never takes **unreachable**. Each fact
   carries its provenance: song or synthetic.
4. darc-cyty builds the **memory model** from the song facts, cloudchaymber's code bounds and
   the external assertions.
5. deity-informant **lifts** once from the union and the model. The result is one plain `.c`
   and one `.h` per state of the song set.
6. wayward-eagle's reducer is applied inside the lift. The consumer then **gates** the
   result: exact replay against the original, zero unbounded accesses, zero unmirrored stores,
   and readability and size budgets (virtuous-cycles, wayward-eagle's census).

## Rules

### Facts

- Certified run facts are the lift's proof. Nothing they give is re-derived statically.
  Observed facts never prove anything.
- The proof is the union of certified facts over the song set. One `.c` serves the set.
  Song-specific sizes and constants are only in the headers, in plain C with no conditionals.
- A fact outside a static bound is a lift error, never a residue to accept.
- Static analysis narrows or checks a decision. It widens one only where the code genuinely
  bounds it (a mask, a compare, a loop bound). A range that is only the domain of a value
  loaded from song data bounds nothing.
- A lift or certification that doesn't finish in seconds has a wrong fact to find. Caps,
  budgets and timeouts are never raised.

### Song set and song data (awhbitahl computes, the consumer chooses)

- The song set holds real states only: the program's songs and the variants the consumer
  declares. Code that the set leaves unrun is reached by synthetic facts. No layer patches
  song data to reach code.
- Song data is constant within a state. Across the set it is the song set's: extents, data
  sizes and headers come from the set's own states, never from synthetic ones.
- For code, song data is variable: synthetic facts vary it.
- A byte is variable if play stores it, if it is song data, or if it is an init-only byte
  whose tested bits differ between states. A byte is fixed if it is unchanging code, or an
  init-only byte that holds the same tested bits in every state.

### Orbits and certification (awhbitahl)

- Close orbits and key situations on the bits control needs, not on whole bytes, and on
  delineated state: index cells of delineated tables, the overrun entries that certified
  accesses reach, and bytes live at the call boundary.
- When the full state repeats within a call budget, certify directly from that orbit. Compose
  segments only for orbits too long to run.
- Bytes play never stores are constants of a state. An indexed read of constant data depends
  only on its index bits. An overrun read depends only on the bytes its certified accesses
  reach.
- A composed certificate is verified independently of the composition: every tabulated
  transition is rerun natively, plus a bounded prefix replay.

### Synthetic facts (awhbitahl)

- A synthetic state varies the bytes play stores, init-only bytes over the values init leaves
  for some song of the set, song data at the bytes the song set reads, and registers over the
  values their callers give them. It varies only the bits the frontier branch needs.
  Unchanging code stays as the program has it, and a pointer or index varies only over the
  addresses the song set reads.
- Synthetic facts shape code (paths, copies, folding), never table extents, song data or header
  sizes.
- Every frontier side ends in one of four ways: closed by a synthetic run; proven unreachable;
  needing a byte or address no state of the set reads; or open, with what was tried.

### Unreachable code (cloudchaymber proves, deity-informant folds)

- A branch side is unreachable only where the code itself makes it so, whatever any byte
  holds: a flag fixed by instructions, a repeated test of a byte nothing stores in between, or
  a guard on every path. A side that depends on any data value, whether song data, stored
  bytes or patched code, is never unreachable: synthetic facts close it, or it stays a deopt
  reported open.

### Memory (darc-cyty)

- Tables are declared at their true extents, in the original memory order.
- A table that play reads past carries annotated overrun entries for the bytes it reaches.
  Song data and unchanging code are ordinary bytes. A variable or self-modified code byte is
  mirrored.
- darc-cyty decides mirrors. A store gets one into an object only where a load of that object
  is a view read, and some certified run of the load reads a byte the store writes. A store
  outside its object does nothing.
- Overrun entries into the next declared object are that object's storage, never copies.
- External memory assertions (table layouts and any other declared fact about memory) are
  always accepted as input. Where an assertion and the facts disagree, the model reports a
  contradiction and never silently picks one.
- darc-cyty takes the footprint and song data from awhbitahl and never recomputes them.

### Lifting (deity-informant)

- The native lift is given the certified executed set and edges, synthetic ones included.
  Code no fact reaches is a de-optimisation exit, not analysed code. Discovery without facts
  is a check, never a source of code.
- Self-modified opcodes and patched jump operands are operations assigned where play stores
  them, never flags tested at the site.
- An access through a self-modified operand takes its addresses from the certified accesses at
  that site.
- An access is served by the object that holds its addresses, whatever established them.
- Every mirror darc-cyty decides is printed as a redundant assign wherever play stores the
  byte. No mirror is dropped.
- Storage is decided by the facts, never by the address class. A byte is a local only where
  the facts hold it scratch and no value of it crosses a call. The two cells of a word share
  one storage.
- An access's addresses and pointer words come from the certified facts. No static pointer
  analysis bounds a lifted access: a lift with no certified facts (the SMC corpus, banked
  memory) reads and writes through exact checked helpers. Page-1 storage is still decided by
  the lift's stack plans, not from the facts (heights, page-1 accesses, scratch).
- The SMC corpus's banked oracle (`smc/banked.py`) keeps observing until awhbitahl's banked
  certification replaces its observation; the oracle's labels and lift check stay in the
  corpus.

### Readability and gates

- deity-informant applies wayward-eagle's rewrites. Rewrites that need machine facts are
  deity-informant's, and C-only rewrites are wayward-eagle's.
- The consumer owns the gates and budgets. Budgets only tighten, and a loosening is accepted
  only by the user.

## Where things live

| Concept | Owner |
|---|---|
| Opcode tables, modes, lengths, cycles, instruction walker | `cloudchaymber.isa` (`opcodes`) |
| ALU (ADC/SBC, decimal mode, ARR/RRA/ISC) | `cloudchaymber.alu` |
| P-Code templates, roles, dependences, bit rules | `cloudchaymber` (`isa`, `flow.semantics`, `cloudchaymber-sem`) |
| Reference interpreter, SLEIGH module | `cloudchaymber` (`vm`, `sleigh`) |
| Control flow, control dependence, instruction bytes of executed code | `cloudchaymber.flow.graph` |
| Plain 6502 index ranges, value sets, static SMC and computed-jump targets, frontier, unreachable sides | `cloudchaymber` (`ranges`, `vsa`, `frontier`) |
| Native execution, assembler | `jennings` |
| Disassembly: linear sweep, recursive descent, byte classes, banking, labels, cross references, text, ACME source and its round trip, the disassembling CLI | `dejennings` |
| C64 memory map, chips, machine, volatile ranges | `vagrant-moses` (`memmap`, `bus`, `machine`) |
| C64 device model, machine description, oracle, call and frame checks, SMC scenarios, the C64 layer of 6502 → C | `levytayshun` |
| Observation (the observed facts type, host-driven runs, effective-address evidence) | `awhbitahl.trace` |
| Intervals and value sets over the lifted program | `deity-informant` (`di-lift::vsa`) |
| Free-running C64 observation: run states, stages, value search, last writers, copies, inputs, drives | `vagrant-moses` (`freerun`, `peripherals`, `copies`, `cuts`; the `freerun` extra) |
| Init's runs, start states, byte provenance | `awhbitahl.provenance` |
| Orbits, certificates, segments, composition | `awhbitahl` (`memo`, `orbit`, `certificate`, `segments`, `compose`) |
| The facts type and its union over the song set | `awhbitahl` (`facts.Facts`, `facts.union`, `synth.join`) |
| Synthetic facts and provenance song/synthetic | `awhbitahl.synth` |
| Footprint, song data | `awhbitahl.facts` (`footprint`, `song_data`) |
| Code coverage | `awhbitahl.coverage` |
| Tables, extents, records, overrun entries, external assertions, pointers and address tables | `darc_cyty.extents` (scalar words: to add) |
| Scalar cells, record-family fields, view reads, mirror decisions | `darc_cyty.cells` |
| C readability rewrites and census | `wayward_eagle` (`c`, `census`) |
| IR, native lift, storage, regions, packing, structuring, printing, harness | `deity_informant` (`wholeprog`, `crates/`, `cgen`) |
| Device-model type, call records, SMC overlay and scenario corpus | `deity_informant` (`devices`, `records`, `sleigh`, `smc`) |
| Song sets, variants, the table oracle, declared layouts, gates | the consumer (gravity-inversion) |
| Budgets | `virtuous-cycles`, configured by the consumer |

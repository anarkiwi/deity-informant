# The stack

## CPU support

Both CPU providers implement the [instruction effects contract](https://github.com/anarkiwi/deity-informant-ir/blob/main/docs/contract.md#services).
Given an instruction site and its bytes, `effects` returns the instruction's
operations and ordered accesses. The shared IR preserves address spaces and
instruction variants. The [analysis library](https://github.com/anarkiwi/deity-informant-analysis)
supplies graph traversal and dataflow solvers. Each CPU defines its register
layout, addressing rules and control transfers.

- [NMOS 6502 and 6510](https://github.com/anarkiwi/deity-informant-6502/blob/main/docs/provider.md)
  use `Nmos.effects`. The CPU provider also supplies reference execution.
  DI supports discovery, whole-program lifting, native execution, replay and
  translation through executable MLIR to C99 for this family.
- The [Z80 provider](https://github.com/anarkiwi/deity-informant-z80/blob/main/docs/provider.md)
  uses `Z80.effects`. It emits arithmetic and flags, conditional transfers,
  block operations, alternate and indexed registers, and separate port accesses.
  Its [corpus](https://github.com/anarkiwi/deity-informant-z80/blob/main/docs/corpus.md)
  includes synthetic routines, compiler-generated code and ZX0 decoders.
- The [6809 provider](https://github.com/anarkiwi/deity-informant-6809/blob/main/docs/provider.md)
  uses `M6809.effects`. It covers every documented encoding that needs no interrupt model.
- The [68000 provider](https://github.com/anarkiwi/deity-informant-68000/blob/main/docs/provider.md)
  uses `M68000.effects`. It covers supervisor mode without exceptions.

The [flat backend](instruction-programs.md) takes any of these providers through
direct discovery, checked execution, observation snapshots and executable
MLIR to C99. It handles dynamic code variants, flat RAM and memory-mapped devices. Interrupts,
timing and machine-specific mappings are outside its scope.

The rest of this guide follows the NMOS pipeline, using C64 SID playroutines
as the main example.

## Terms

| Term | Meaning | Owner |
|---|---|---|
| disassembly | Instructions, byte classes and labels of an image, rendered as text or as ACME source that reassembles to the same bytes | dejennings |
| memory map | The machine's hardware address map: chip windows, registers and their bits, CPU port, banking, vectors | retrochipmap (`machine`) |
| read model | What a device register may answer, given the writes so far | retrochipmap (`reads`) |
| memory model | The program's memory objects: tables, extents, records, words, pointers, overrun entries, mirrors | deity-informant-memory |
| record table | A table whose entries are records of fields | deity-informant-memory |
| call records | A machine's per-call registers, I/O and RAM, which the lift is replayed against | deity-informant (`records`) |
| observed facts | What one run is seen to do. Diagnostic only, never a proof | deity-informant-evidence (`trace`: the type, and host-driven runs); vagrant-moses (`freerun`: C64 runs) |
| certified facts | Exact facts over a routine's whole orbit from one start state, proven by a verified certificate: one type, `facts.Facts` | deity-informant-evidence (`runfacts.certify`, `facts`) |
| synthetic facts | Certified facts of runs from synthesized states that reach code the song set leaves unrun | deity-informant-evidence (`synth`) |
| song set | The start states the lift serves: init's state for every song of the program, plus every variant the consumer declares | the consumer chooses it; deity-informant-evidence `provenance` computes it |
| variant | A program image of the same player with other song data, declared by the consumer, with its own header | the consumer |
| song data | The bytes play reads, minus those it may write, minus those it executes | deity-informant-evidence (`facts.song_data`) |
| frontier | The branch sides and code that no certified run takes | deity-informant-analysis (`frontier`) |
| unreachable | A branch side the code itself never takes, whatever any byte holds (*Unreachable code*) | deity-informant-analysis (`frontier`) |

## Layers

Dependencies point one way. Each library depends only on the libraries above it in this table:

| Library | Job | Owns | Never |
|---|---|---|---|
| retrochipmap | Static machine facts | Chip windows and mirrors, register, bit and firmware names, banking, video timing and read models, for Python and Rust | Emulation, media, ROM images or analysis |
| deity-informant-ir | Shared representation | Instruction and operand types, typed snapshots, access identities and the Rust and Python codecs | CPU semantics |
| deity-informant-6502 | NMOS instruction semantics | Opcode tables, lengths, cycles, P-Code templates, ALU, reference VM and SLEIGH | Whole-program proofs |
| deity-informant-z80 | Z80 CPU | Instruction effects, flat program inputs and emulator reference | Whole-program lifting or device models |
| deity-informant-6809 | 6809 CPU | Instruction effects and flat program inputs | Interrupts, whole-program lifting or device models |
| deity-informant-68000 | 68000 CPU | Instruction effects and flat program inputs | Exceptions, whole-program lifting or device models |
| deity-informant-analysis | Static analysis | Graphs, lattice operations, masks and worklists. The NMOS extra adds flow, ranges, VSA, frontier and the native solver. | Collecting run evidence |
| jennings | Executing code natively, deciding nothing | the native NMOS 6510 core, bus, banked `NativeMemory`, the device C ABI (`machine`), assembler, ACME, the py65 surface | ISA tables of its own; analysis; disassembly; machine-specific knowledge |
| dejennings | Presenting code without running it | linear sweep, the recursive-descent driver (over deity-informant-analysis's successors, resolution and unreachable sides), byte classes, CPU-port banking and hardware names (from vagrant-moses' memory map), labels and symbol files, cross references, text, ACME source and its round trip through jennings' assembler, the py65-compatible instruction text, loaders of PRG, VICE snapshot, dump and raw images, the disassembling CLI | Deciding successors, computed targets or unreachable sides itself; importing deity-informant-evidence or deity-informant-memory (run facts and extents enter as plain data); C |
| deity-informant-evidence | What running proves | `trace` (observation), `provenance` (init's runs, start states, byte provenance), `memo`, `orbit`, `runfacts`, `certificate`, `components`, `segments`, `compose`, `facts` (the facts types, their union over the song set, footprint, song data), `synth`, run taint, `coverage` (maps, the coverage.py plugin and sidecars; coverage listings are presentation and live in the consumer, jennings-handler) | Static analysis over code; memory objects; C; any one machine's hardware |
| deity-informant-memory | Program memory objects | Extents, records, word and pointer layouts, overrun classification and declarations. DI's memory adapter supplies masks, facts and bank mappings. | Running code or choosing C storage |
| deity-informant-emitc | Compile standard MLIR to C99 | Integer expressions, control flow, C declarations, source maps and diagnostics | Machine-specific facts, instruction decoding or memory discovery |
| deity-informant | Lift machine code to executable MLIR and coordinate C generation | `wholeprog`, `crates/` and `cgen` handle the native lift, deopts, storage, MLIR lowering, state partitioning and replay. `devices`, `records`, `sleigh` and `smc` support the native form of read models, call records and SMC tests. | Producing certificates, choosing external table declarations or embedding a C printer |

Beside the layers:

| Library | Job | Position |
|---|---|---|
| vagrant-moses | The emulated C64: bus, ROMs, chips, media, cycle-exact machine; observing a program, snapshot or tune running free on it (`freerun`) | Platform. Its core depends on jennings only, and dejennings depends on that core. Only its `freerun` extra depends on deity-informant-evidence, whose `trace.Facts` it fills; deity-informant-evidence never depends on vagrant-moses. |
| consumer's C64 host | C64 host, oracle, call and frame checks, SMC scenarios | Integrates the platform and lifter for C64 replay. |
| pypsid | SID files: PSID/RSID headers v1-v5, parse and write | Leaf library with no stack dependencies. Consumers read `.sid` through it. |
| pysidtracker | Tracker formats and SID-specific tooling | Consumer of jennings, deity-informant-6502, deity-informant-analysis, vagrant-moses and pypsid |
| jennings-handler | The C64 reverse-engineering app: loads any C64 file (PRG, VICE snapshot, `.sid`, disk and tape images, archives), runs it for facts and disassembles it | Consumer that composes dejennings, pypsid, vagrant-moses, deity-informant-evidence and deity-informant-memory, and only composes library calls |
| stairclymer | 6502 superoptimiser | Uses deity-informant-6502 for semantics and deity-informant-analysis for roles |
| sidlifter | SID playroutines lifted: song sets, variants, the table oracle, external assertions, gates | Consumer of all of the above |
| virtuous-cycles | Metric budgets that can only tighten | Generic tool with no stack knowledge. Consumers configure it. |

Inputs and outputs that cross each boundary:

| From | To | Data |
|---|---|---|
| retrochipmap | deity-informant, consumers | `Machine`: named registers, volatile ranges, regions and banking; `Model`: what device reads answer |
| deity-informant-6502 | NMOS consumers | Opcode tables and P-Code templates |
| deity-informant-analysis | NMOS consumers | `flow.semantics.Role`, bit rules, `flow.graph.Graph`, ranges and value sets, `frontier.Frontier`, unreachable sides `{(branch, target): why}` (`frontier.unreachable`) |
| jennings | deity-informant-evidence | `NativeMPU`/`NativeMemory`, saved states, per-access records, device hooks |
| deity-informant-analysis | dejennings | `flow.graph` `LEN`/`STOPS`/`successors`/`return_edges`/`instruction_bytes`, `vsa.step`, `vsa.resolve.Tables`, `frontier.unreachable` |
| jennings | dejennings | the ACME assembler (`acme.Acme`, `canonical`), symbol-file reading, the 6510 for traced calls |
| vagrant-moses | dejennings | memory map and banking, register and KERNAL names, vectors, the volatile I/O window, BASIC `SYS` lines |
| deity-informant-memory, consumer | dejennings | run facts as a plain-data `Oracle` (the consumer makes it of deity-informant-evidence's plain `trace.Facts` and coverage maps), extents as plain-data `Extent`s, symbols |
| dejennings | consumers | `Listing` (instructions, byte classes, labels, rows, resolutions, unresolved transfers, pruned sides, banks), text, ACME source |
| consumer | deity-informant-evidence | image, init and play entries, songs, declared variants, volatile ranges, device machine |
| deity-informant-evidence | deity-informant-memory, deity-informant, consumers | `provenance.State` start states, one facts type `facts.Facts` and its union, `synth.Synthesized` and `synth.join` (each fact's provenance: song or synthetic), `facts.footprint`/`song_data` masks, `trace` observed facts (diagnostics) |
| deity-informant-evidence | vagrant-moses' `freerun` extra | the `trace.Facts` type, `copies.runs` |
| consumer | deity-informant-memory | external assertions (`Declaration`: table layouts and any other declared memory fact) |
| deity-informant-memory | deity-informant | `Layout`: objects, extents with proofs, overrun entries by kind, pointers and address tables, contradictions; `Cells`: scalar cells, record-family fields, mirrors `(store pc, bytes, object, always)` |
| deity-informant | deity-informant-emitc | Executable MLIR with explicit initialized storage, ordinary host calls and opaque source locations |
| deity-informant-emitc | deity-informant | C99 source, declarations, diagnostics and per-line locations |
| vagrant-moses | consumers | entries, the machine for replay; from `freerun`, observed `trace.Facts`, run states and stages |
| consumer's C64 host | consumers | the C64 device model (a `retrochipmap.Model`), machine description, oracle, call and frame checks |
| deity-informant | consumers | `.c`, one `.h` per state of the song set, `info` (traps, allocations, source maps, emission counts and fold decisions) |

## Placing a capability

Ask in order and stop at the first yes:

1. Is it a static fact about a machine's hardware (address windows, register names, banking,
   timing constants, what a read may answer)? Then retrochipmap. Does it emulate the C64 (chips,
   ROMs, media), or observe a program as it runs free on that machine? Then vagrant-moses. SID files go to pypsid and tracker formats to pysidtracker; loading a container is composed in the consumer, on vagrant-moses' media.
2. Does it say what an instruction is or does (tables, P-Code, ALU, bit rules), or interpret
   that semantics as a reference? Then the corresponding CPU provider.
3. Does it decide something about plain 6502 code without running it (control flow, decode walks, value
   sets, ranges, static need and stored bits, computed-jump targets, self-modification by value
   sets, frontier, unreachable sides)? Then deity-informant-analysis. Run facts may enter only as oracle
   inputs (`flow.memory`). The descent that drives these to present a listing is dejennings'
   (rule 5).
4. Does it execute code and decide nothing? Then jennings.
5. Does it present code as instructions, byte classes, labels, cross references, listings or
   source, or prove such source reassembles? Then dejennings. Per-instruction semantics,
   successor primitives, computed-target resolution and unreachable sides stay deity-informant-analysis's;
   dejennings drives them.
6. Does it run the program and conclude anything from the runs (observation, provenance, start
   states, orbits, certificates, composition, synthetic facts, run taint, coverage, footprint,
   song data)? Then deity-informant-evidence.
7. Is it about the program's memory objects (tables, extents, records, words, pointers,
   overrun entries, which stores need mirrors, external assertions, layout recovery)? Then
   deity-informant-memory.
8. Does it translate a verified MLIR module to C without machine knowledge? Then
   deity-informant-emitc.
9. Does it turn machine facts and the memory model into executable MLIR, handle
   per-state initialization, or replay the compiled lift? Then deity-informant.
   This includes interval and value-set analysis over di-lift's own program. Its instruction
   variants, certified run facts, address sets and deopt paths determine which values can
   reach each access. Opcode semantics and analyses that need only plain 6502 code and
   memory oracles belong in deity-informant-analysis.
10. Is it specific to a player family, a song set, a corpus, a gate or a budget? Then the
   consumer. A generic ratchet goes to virtuous-cycles.

Tie-breakers:

- **Static or dynamic.** A result that depends on running the original program is
  deity-informant-evidence's. A computation that only reads run facts as inputs goes to deity-informant-analysis if it
  is over plain code, deity-informant if it needs the lifted program, or deity-informant-memory if it
  is over memory objects.
- **Lowest sufficient layer.** A capability goes in the lowest layer that already has all its
  inputs. One that reads a higher layer's output, such as the lifted IR, is first restated on
  lower inputs and then moved. It never moves down by importing upward.
- **Decide or emit.** The layer that decides owns the rule, and the layer that emits takes the
  decision as data. deity-informant-memory supplies table extents to deity-informant.
  deity-informant-analysis proves sides unreachable, deity-informant-evidence gives the proof's inputs, and
  deity-informant folds the sides.
- **Generic or specific.** Anything that holds for any 6502 program goes in a library. Player,
  tune or corpus knowledge stays in the consumer.
- **Tools follow capability.** A diagnostic lives in the `tools/` of the repo that owns what it
  measures. A consumer tool only composes library calls and never re-implements them.

One owner per capability. A layer that needs something a lower layer lacks adds it there. No
layer keeps a copy of another's capability or re-exports its API, and shims are never used.

## Data flow

1. The consumer gives the **song set**: the program, its songs and its declared variants.
   deity-informant-evidence `provenance` runs init for each one and gives the start states and their
   provenance.
2. deity-informant-evidence **certifies** play from every start state. The certified facts are exact over
   play's whole orbit: executed code, edges, accesses per site, cells, stored values, fetches
   and pointer bases. deity-informant-evidence `facts` gives their union.
3. deity-informant-analysis gives the **frontier** of the union. deity-informant-evidence **synthesizes** facts for it,
   and deity-informant-analysis proves the sides the code itself never takes **unreachable**. Each fact
   carries its provenance: song or synthetic.
4. deity-informant-memory builds the **memory model** from the song facts, deity-informant-analysis's code bounds and
   the external assertions.
5. deity-informant **lifts** from the union and the memory model. It lowers one
   executable MLIR module per initial state, then partitions common code and
   initialized storage. See [MLIR inspection](planner.md).
6. deity-informant-emitc verifies the MLIR with `mlir-opt` and emits C99.
   [C generation](cgen.md) provides a shared code body and a header for each
   state. The consumer checks replay and applies its cost budgets.

## Rules

### Facts

- Certified run facts are the lift's proof. Nothing they give is re-derived statically.
  Observed facts never prove anything.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- The proof is the union of certified facts over the song set. One `.c` serves the set.
  The initialized data and optional prologue belong to each state’s header.  (`test_split_units_replay_each_state`)
- A fact outside a static bound is a lift error, never a residue to accept.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- Static analysis narrows or checks a decision. It widens one only where the code genuinely
  bounds it (a mask, a compare, a loop bound). A range that is only the domain of a value
  loaded from song data bounds nothing.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- A lift or certification that doesn't finish in seconds has a wrong fact to find. Caps,
  budgets and timeouts are never raised.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))

### Song set and song data (deity-informant-evidence computes, the consumer chooses)

- The song set holds real states only: the program's songs and the variants the consumer
  declares. Code that the set leaves unrun is reached by synthetic facts. No layer patches
  song data to reach code.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- Song data is constant within a state. Across the set it is the song set's: extents, data
  sizes and headers come from the set's own states, never from synthetic ones.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- For code, song data is variable: synthetic facts vary it.  (`test_synthetic_facts_fold_voices_and_the_diff_names_each_voices_run`)
- A byte is variable if play stores it, if it is song data, or if it is an init-only byte
  whose tested bits differ between states. A byte is fixed if it is unchanging code, or an
  init-only byte that holds the same tested bits in every state.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))

### Orbits and certification (deity-informant-evidence)

- Close orbits and key situations on the bits control needs, not on whole bytes, and on
  delineated state: index cells of delineated tables, the overrun entries that certified
  accesses reach, and bytes live at the call boundary.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- When the full state repeats within a call budget, certify directly from that orbit. Compose
  segments only for orbits too long to run.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- Bytes play never stores are constants of a state. An indexed read of constant data depends
  only on its index bits. An overrun read depends only on the bytes its certified accesses
  reach.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- A composed certificate is verified independently of the composition: every tabulated
  transition is rerun natively, plus a bounded prefix replay.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))

### Synthetic facts (deity-informant-evidence)

- A synthetic state varies the bytes play stores, init-only bytes over the values init leaves
  for some song of the set, song data at the bytes the song set reads, and registers over the
  values their callers give them. It varies only the bits the frontier branch needs.
  Unchanging code stays as the program has it, and a pointer or index varies only over the
  addresses the song set reads.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- Synthetic facts shape code (paths, copies, folding), never table extents, song data or header
  sizes.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- Every frontier side ends in one of four ways: closed by a synthetic run; proven unreachable;
  needing a byte or address no state of the set reads; or open, with what was tried.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))

### Unreachable code (deity-informant-analysis proves, deity-informant folds)

- A branch side is unreachable only where the code itself makes it so, whatever any byte
  holds: a flag fixed by instructions, a repeated test of a byte nothing stores in between, or
  a guard on every path. A side that depends on any data value, whether song data, stored
  bytes or patched code, is never unreachable: synthetic facts close it, or it stays a deopt
  reported open.  (`test_synthetic_unreachable_side`)

### Memory (deity-informant-memory)

- Tables are declared at their true extents, in the original memory order.  (`test_detected_table_replay`)
- An access past a table's end never changes the table's extent. The layout records the
  access and the bytes it reaches, which belong to the objects that follow.  (`test_short_declaration_preserves_certified_store`)
- External memory assertions (table layouts and any other declared fact about memory) are
  always accepted as input. Where an assertion and the facts disagree, the model reports a
  contradiction and never silently picks one.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- DI supplies the memory library with footprint and song data from the evidence provider.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))

### Lifting (deity-informant)

- The native lift is given the certified executed set and edges, synthetic ones included.
  Code no fact reaches is a de-optimisation exit, not analysed code. Discovery without facts
  is a check, never a source of code.  (`test_code_no_run_reaches_is_a_deopt`)
- The lift uses the certified opcode variants and the addresses reached through
  patched operands.  (`test_overlaid_code_is_lifted_as_the_states_hold_it`)
- Tables and variables stay where the program has them. A flat allocation covers the whole
  of every table its accesses touch, with the variables between them at their original
  offsets, and each name is an alias of its place there. An access past a table's end is a
  run-time condition: it reaches whatever follows, and nothing is copied or mirrored for it.  (`test_a_shorter_declared_table_reads_on_into_its_overrun_entries`)
  The [layout check](layout-check.md) enforces this on compiled C: it reads the program's
  memory back through the address of each C object, compares it with the original machine and
  fails an object that is moved, copied, mirrored, split or packed.  (`test_translation_keeps_the_layout`)
- A table declaration describes the logical object. The [extent replay tests](../tests/test_extents.py)
  check observable writes past a short declaration against the original machine.  (`test_short_declaration_preserves_certified_store`)
- The optimizer can promote scratch bytes to SSA when all paths write them
  before use. Dynamic accesses keep their possible targets in memory.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- The [SMC scenarios](smc-scenarios.md) also check native lifts without certified
  facts, including programs that use banked memory.  (`test_banked_programs_lift_or_classify_to_gap`)

### C generation and validation

- deity-informant resolves device behavior, memory aliases and checks before C
  generation. The standalone compiler accepts ordinary MLIR operations and
  preserves source locations for the caller.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))
- The consumer chooses the replay oracle, supported workloads and cost budgets.  ([unenforced](https://github.com/anarkiwi/deity-informant/issues/843))

## Where things live

| Concept | Owner |
|---|---|
| Opcode tables, modes, lengths, cycles, instruction walker | `deity_informant_6502.isa` (`opcodes`) |
| ALU (ADC/SBC, decimal mode, ARR/RRA/ISC) | `deity_informant_6502.alu` |
| P-Code templates, roles, dependences, bit rules | `deity_informant_6502.isa` and `deity_informant_analysis.flow.semantics` |
| Reference interpreter, SLEIGH module | `deity_informant_6502` (`vm`, `sleigh`) |
| Control flow, control dependence, instruction bytes of executed code | `deity_informant_analysis.flow.graph` |
| Plain 6502 index ranges, value sets, static SMC and computed-jump targets, frontier, unreachable sides | `deity-informant-analysis` (`ranges`, `vsa`, `frontier`) |
| Native execution, assembler | `jennings` |
| Disassembly: linear sweep, recursive descent, byte classes, banking, labels, cross references, text, ACME source and its round trip, the disassembling CLI | `dejennings` |
| Machine maps: chip windows, register names, banking, volatile ranges, video timing | `retrochipmap` (`machine`) |
| Device-model type and read models | `retrochipmap` (`reads`) |
| Emulated C64: bus, chips, machine | `vagrant-moses` (`bus`, `machine`) |
| C64 device model, machine description, oracle, call and frame checks, SMC scenarios, the C64 layer of 6502 → C | the consumer's C64 host |
| Observation (the observed facts type, host-driven runs, effective-address evidence) | `deity_informant_evidence.trace` |
| Intervals and value sets over the lifted program | `deity-informant` (`di-lift::vsa`) |
| Free-running C64 observation: run states, stages, value search, last writers, copies, inputs, drives | `vagrant-moses` (`freerun`, `peripherals`, `copies`, `cuts`; the `freerun` extra) |
| Init's runs, start states, byte provenance | `deity_informant_evidence.provenance` |
| Orbits, certificates, segments, composition | `deity-informant-evidence` (`memo`, `orbit`, `certificate`, `segments`, `compose`) |
| The facts type and its union over the song set | `deity-informant-evidence` (`facts.Facts`, `facts.union`, `synth.join`) |
| Synthetic facts and provenance song/synthetic | `deity_informant_evidence.synth` |
| Footprint, song data | `deity_informant_evidence.facts` (`footprint`, `song_data`) |
| Code coverage | `deity_informant_evidence.coverage` |
| Tables, extents, records, overrun entries, external assertions, pointers and address tables | `deity_informant_memory.extents` (scalar words: to add) |
| Scalar cells, record-family fields, view reads, mirror decisions | `deity_informant_memory.cells` |
| MLIR verification and C99 emission | `deity_informant_emitc` (`emit`) |
| Native lift, storage, MLIR lowering, partitioning and replay | `deity_informant` (`wholeprog`, `crates/`, `cgen`) |
| Read models for the native lifter, call records, SMC overlay and scenario corpus | `deity_informant` (`devices`, `records`, `sleigh`, `smc`) |
| Song sets, variants, the table oracle, declared layouts, gates | SID applications |
| Budgets | `virtuous-cycles`, configured by the consumer |

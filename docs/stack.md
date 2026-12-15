# The stack

The libraries that lift a 6502 program, usually a C64 SID playroutine, to C, and how they connect.
This is the single description of the stack: the other libraries' docs link here rather than
repeating it.

## Layers

Dependencies point one way, from the bottom of this table up:

| Library | Its job | Not its job |
|---|---|---|
| [cloudchaymber](https://github.com/anarkiwi/cloudchaymber) | What code means without running it: the ISA tables (`cloudchaymber.isa`, the only copy), P-Code semantics and templates, the SLEIGH module, the reference VM, static analysis (flow, ranges, strided, masks), the frontier of unrun code and infeasibility proofs | Running programs; deciding anything from runs |
| [jennings](https://github.com/anarkiwi/jennings) | Running code: the native NMOS 6510 core, assembler and disassembler (`jennings dis`/`xref`) | ISA tables of its own (it builds from cloudchaymber's); analysis; C64 knowledge |
| [awhbitahl](https://github.com/anarkiwi/awhbitahl) | What running proves: observation, init provenance, certified run facts, orbits, segmentation and composition, synthetic facts for unrun code, the certificate cache, coverage | Table layout; lifting; static analysis beyond its own primitive rules |
| [darc-cyty](https://github.com/anarkiwi/darc-cyty) | What memory is: tables and their extents, overrun entries, mirrored variables and self-modified cells, records, external memory assertions and their contradictions with the facts; it takes song data from awhbitahl | Running code; emitting C |
| deity-informant | Turning facts and the memory model into C: the IR, the native lift, object and region placement, the C printer | Re-deriving facts, layout or semantics the layers below give |

Consumers: [gravity-inversion](https://github.com/anarkiwi/gravity-inversion) (SID playroutines,
their song sets and the lift gates), [vagrant-moses](https://github.com/anarkiwi/vagrant-moses)
(the C64 machine, banked memory), [pysidtracker](https://github.com/anarkiwi/pysidtracker),
[stairclymer](https://github.com/anarkiwi/stairclymer) (superoptimisation).

A capability lives in exactly one layer. A layer that needs something a lower layer lacks adds it
there. A higher layer never keeps a copy, and no layer re-exports another's API.

## Data flow

1. The consumer gives the **song set**: every start state the lift must serve. For a tune that is
   every song plus every patched variant. Init's runs give the start states and their provenance
   (awhbitahl).
2. awhbitahl **certifies** play from every start state of the set. Certified facts are exact over
   play's whole orbit: executed code, edges, accesses per site, cells, stored values, fetches,
   pointer bases.
3. awhbitahl's **synthetic facts** run the code the song set leaves unrun, so every statically
   reachable path has facts. Each fact carries its provenance: song or synthetic.
4. darc-cyty builds the **memory model** from the certified facts, cloudchaymber's code bounds and
   any external assertions.
5. deity-informant **lifts** once, from the union over the song set, to one plain C file per tune
   plus one header per song or variant.
6. The consumer **gates** the result: replay against the original, zero unbounded accesses, and
   readability and size budgets.

## Rules

### Facts

- Certified run facts are the lift's proof. Nothing they give is re-derived statically.
- The proof is the union of certified facts over the song set. One `.c` serves every song of the
  set, with song-specific sizes and constants only in the headers, in plain C with no conditionals.
- A fact outside a static bound is a lift error, never a residue to accept.
- Static analysis narrows or checks a decision. It widens one only where the code genuinely bounds
  it: a mask, a compare or a loop bound gives a table's true end. A range that is only the domain
  of a value loaded from song data bounds nothing.
- A lift or certification that doesn't finish in seconds has a wrong fact to find. Caps, budgets
  and timeouts are never raised.

### Orbits and certification (awhbitahl)

- Close orbits and key situations on the bits control needs, not whole bytes.
- When the full state repeats within a call budget, certify directly from that orbit. Compose
  segments only for orbits too long to run.
- Bytes play never stores are constants. An indexed read of constant data depends only on its
  index bits. An overrun read depends only on the bytes its certified accesses reach.
- A composed certificate is verified independently of the composition: every tabulated transition
  rerun natively, plus a bounded prefix replay.

### Synthetic facts (awhbitahl)

- A synthetic state varies the bytes play stores, init-only bytes over the values init leaves for
  some song of the set, song data at the bytes the song set reads, and registers over the values
  their callers give them. It varies only the bits the frontier branch needs. Unchanging code stays
  as the tune has it, and a pointer or index varies only over the addresses the song set reads.
- Synthetic facts shape code (paths, copies, folding), never table extents, song data or header
  sizes.
- Every frontier ends as closed, proven infeasible, needing song data the set lacks, or open with
  what was tried.

### Memory (darc-cyty)

- Tables are declared at their true extents, in the original memory order.
- A table that play reads past carries annotated overrun entries for the bytes it reaches. Song
  data and unchanging code are ordinary bytes. A variable or self-modified code byte is mirrored by
  a redundant assign wherever play stores it.
- Song data is the bytes play reads, minus those it may write, minus those it executes, each load
  site at its exact addresses.
- External memory assertions (table layouts, and any other declared fact about memory) are always
  accepted as input. Where an assertion and the facts disagree, the model reports a contradiction
  and never silently picks one.

### Lifting (deity-informant)

- The native lift is given the certified executed set and edges. Code no fact reaches is a
  de-optimisation exit, not analysed code.
- Self-modified opcodes and patched jump operands are operations assigned where play stores them,
  never flags tested at the site.
- An access through a self-modified operand takes its addresses from the certified accesses at
  that site.
- An access is served by the object that holds its addresses, whatever established them.

## Where things live

| Concept | Owner |
|---|---|
| Opcode tables, modes, lengths, cycles | `cloudchaymber.isa` |
| Instruction semantics, reference VM | `cloudchaymber` (semantics, `vm`) |
| Index ranges, value flow, unrun frontier, infeasibility | `cloudchaymber` (`ranges`, `flow`, `frontier`) |
| Native execution | `jennings` |
| Observation, init provenance | `awhbitahl` (`trace`, `runfacts`, `provenance`) |
| Certified facts and their union over the song set, orbits, composition, synthetic facts | `awhbitahl` (`runfacts`, `facts`, `certificate`, `synth`) |
| Song data and the footprint (certification uses them) | `awhbitahl` (`facts.song_data`, `footprint`) |
| Tables, overruns, mirrors, records, external assertions | `darc-cyty` |
| IR, objects, regions, C | `deity-informant` |
| Song sets, variants, gates, the table oracle | the consumer (gravity-inversion) |

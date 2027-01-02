# Adapters: memory, evidence, underlay and devices

The family libraries are CPU- and machine-neutral in intent. DI holds the glue
that turns NMOS-specific facts into their inputs. That glue is four units.

Reference: [underlay.md](../underlay.md), [certified.md](../certified.md),
[machine-profiles.md](../machine-profiles.md), and the
[rules](../stack.md#rules) for which library owns which decision.

## Responsibility

| Unit | Lines | Adapts | To |
|---|---|---|---|
| `memory_adapter/extents.py` | 348 | Certified facts, images, NMOS data flow from `deity_informant_analysis.flow` | `deity_informant_memory.layout` / `declared` / `observed` input records |
| `memory_adapter/typed.py` | 188 | Executed pointer constructions and VIC-II register snapshots | Presentation types for rows |
| `memory_adapter/display.py` | 72 | VIC-II and CIA register values | Which memory the video chip selects; cycle-aligned bus accesses |
| `underlay.py` | 304 | Certified runs and the 6510 port | For each instruction, whether a volatile address is the device or the RAM below |
| `devices.py` | 35 | `retrochipmap.Model` | The native lifter's register rows |
| `records.py` | 160 | Machine call records | The packed layout `Program.check` reads ([records.md](../records.md)) |
| `cgen/__init__.py` `_lift` (`:123`) | — | `Translation(proof, synthetic, tables, under, devices, …)` | Arguments of `program.lift` |

## Memory adapter

### Inputs and outputs

`extents.layout(facts, images, entries, volatile, names, code=None, *, machine=None)`
(`memory_adapter/extents.py:324`) builds an `extents.Program` (`:67`, a
subclass of `deity_informant_analysis.flow.program.Program`), normalizes it
(`normalize`, `:264`) into the memory library's input, and calls
`deity_informant_memory.layout`. It returns the memory library's `Layout` with
one attribute added: `result.context = P` (`:328`).

`declared(...)` (`:332`) does the same against a caller's table declaration.
`observed(...)` (`:340`) reports adjacent observed data without inferring
bounds.

### What `normalize` decides

For each executed instruction the adapter emits its accesses with an address
form (`_accesses`, `:202`), its transfer (`_transfer`, `:227`), pointer pairs
(`_pointers`, `:169`) and a class (`_classes`, `:107`). It reads these from
`deity_informant_6502.isa` (`addressing`, `pointer_pair`, `REGISTER_NAMES`) and
`deity_informant_analysis.flow` (`memory`, `semantics`, `graph.inductions`,
`graph.copies`).

This is the correct side of the boundary for 6502 knowledge: the memory
library stays CPU-neutral and the adapter knows addressing modes. The rule in
[stack.md](../stack.md#memory-deity-informant-memory) is that the memory
library decides objects and the adapter only projects evidence.

### Invariants

- The stack page and volatile ranges are never data objects
  (`observed`, `:346`; `NONVALUE`, `:49`).
- `result.context` is attached after the fact. Callers that want machine
  context read an attribute the memory library's type does not declare.

### Known limits

- `display.py` and `typed.py` are C64 video knowledge (VIC-II, CIA, colour
  RAM). `memory_adapter/__init__.py` calls the package "machine-specific
  layout evidence and presentation"; two of its three modules are specific to
  one machine and nothing in DI's lifting path imports them
  (`memory_adapter.typed` has fan-in 0 within DI). *Inferred*: they serve a
  consumer's memory display.

## Underlay

### Responsibility

On a machine with a bank port, a volatile address is a device under some port
values and RAM under others. `underlay.below` (`underlay.py:254`) answers, per
instruction, which it reaches, from the port value the certified runs show at
that instruction, carried along transfers into code no run took
(`follow`, `:179`).

### Inputs and outputs

| Function | Input | Output |
|---|---|---|
| `Port(io, dir=0, data=1, mask=7)` (`:27`) | The port's cells and which values map devices in | — |
| `certify(images, entry, volatile, port, calls)` (`:133`) | Images and a port | Run facts through `deity_informant_evidence.runfacts` |
| `flat(facts, images)` (`:141`) | Banked facts | Facts over one flat space |
| `below(images, facts, under, volatile, proof=None)` (`:254`) | Facts and an `Under` | `Below`: per-PC space of each access |
| `memory(facts, found, volatile)` (`:285`) | — | Evidence and spans for the memory adapter |

### Soundness condition

An instruction is lifted as reaching RAM only where every run shows the port
mapping RAM there, and the emitted code tests the port where runs disagree
(`cgen/emit.py:167`–`:182`, `either`). An access no fact places raises
`Unmapped` (`underlay.py:22`); `program.lift` raises it when a program uses RAM
below a device and its proof has no port (`cgen/program.py`, in `lift`).

### Known limits

- `Port.machine` accepts only a three-bit port at `$00`/`$01`
  (`underlay.py:49`–`:51`): the abstraction is general, the one supported
  instance is the 6510's.
- Opcode encodings for `PHP`, `PLP`, `LDA #`, `STA zp`, `JMP abs`, `INC`,
  `DEC` are matched directly (`underlay.py:15`–`:18`) to follow port values
  through code. This is a hand-written transfer function for one port idiom
  set, beside the general one in `deity-informant-analysis`.

## Devices

`devices.lower(model, volatile)` (`devices.py:17`) flattens a
`retrochipmap.Model` into rows the Rust lifter reads: for each canonical
register, whether it latches, which bits read as ones, which are live, its
control register and mask, and a 256-bit set of possible answers per control
value. The native lift uses this to bound what a device read can return.

Soundness rests entirely on the model: DI does not check a device model
against anything.

## Evidence inputs

`cgen.Translation` (`cgen/__init__.py:35`) is the record a caller fills:
`proof` (certified `facts.Facts`), `synthetic`, `tables`, `under`, `devices`,
`live`, `loaded`, `states`, `prologue`, `iterator`. DI computes none of these;
[the rules](../stack.md#orbits-and-certification-deity-informant-evidence)
assign them to `deity-informant-evidence`. DI's own contribution is
`program._given`, `_unproven`, `_unreachable`, `_only_run` and `orbit_values`
(`cgen/program.py:433`–`:502`), which select and reshape facts for the two
lifts.

## Extension points

- Another bank port: a `Port` with other cells, once `Port.machine` and the
  evidence library's `banked.Map` accept it.
- Another device model: any `retrochipmap.Model`.
- External table declarations: `tables=` ([cgen.md](../cgen.md#external-data-names)).

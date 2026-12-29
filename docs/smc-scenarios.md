# SMC scenarios

A framework that *generates* (not hand-enumerates) the self-modifying-code (SMC) scenarios a
6502/6510 program on a machine can present to the whole-program lifter, labels them with
emulators other than the lifter, verifies the set is complete, and drives lift tests against a
strict-xfail expectation table per machine. It lives in the `deity_informant.smc` package
(`deity_informant/smc/`) with the regenerator [`tools/smcgen.py`](../tools/smcgen.py).

## Definition

During a lifted call the lifter (`deity_informant.wholeprog`, `crates/di-lift`) assumes: code
bytes keep their lift-time values except known cells; control values (vectors, return
addresses) behave as in the facts; memory is flat or seen through a host's bank map; and
nothing but the instruction stream changes state. A scenario is a causal path that violates
one of these at a fetch. Its feature tuple is `(writer x channel, target role, timing,
mapping)`.

## Machine descriptions

Every scenario question is asked of a machine description, `machines.Machine`:

| Field | Meaning |
|---|---|
| `roles` | each target role's fetch region `(lo, hi)` |
| `windows` | each mapping's windows; a fetched byte of the mapping lies in one |
| `interrupts` | the interrupt sources (`irq`, `nmi`), each adding its push writer |
| `port` | the bank port's `(dir, data)` addresses, or None for a machine that does not bank |
| `io` | the I/O window `(lo, hi)` |
| `view` | `view(bits, addr)`: `ram`, `rom` or `io` under the effective port bits |
| `devices` | writers a device adds beside the CPU, by channel (DMA) |
| `device_roles` | roles only the CPU writes (device registers) |
| `rom_vectors` | the role a pointer ROM code reads takes, by the pointer's addresses |

Two ship, in `machines.MACHINES`:

- `FLAT`: the 6510 over flat RAM, no port, no interrupt source.
- `BANKED`: a synthetic port-banked 6510. The port at `$00`/`$01` pages a low ROM at
  `$8000-$9FFF` (bit 0), a high ROM at `$F000-$FFFF` (bit 1) and an I/O window at
  `$C000-$CFFF` (bit 2) over RAM; an undriven port bit reads 1. Its ROM is a fill with an
  `RTS` at `$F000`, `LDA #$5A; RTS` at `$F001` and vectors to RAM hooks (`NMI_HOOK`,
  `IRQ_HOOK`) a program places its handlers at. It has IRQ and NMI sources.
  `machines.banked_map()` is its bank map for `wholeprog.lift(bank=...)`.

A downstream package describes its own machine the same way and asks the same functions.

## Axes and their derivation

`deity_informant.smc.space` reads the axes off the CPU and the machine, never a hand list.

- **writer x channel**: every opcode's P-Code template (`cloudchaymber.isa.lift`) is
  scanned for STORE micro-ops; each store's effective-address dataflow is walked to classify
  its channel (`zp`, `zp_indexed_wrap`, `abs`, `abs_indexed`, `indirect`, `sp_rel`,
  `unstable_high` for the SHA/SHX/SHY/TAS high-byte AND) and its RMW flag
  (`cloudchaymber.isa.is_rmw`). The machine adds its writers (`Machine.writers`): the interrupt
  entry pushes, BRK's push, its devices' and, with a port, `cpu_port` (taking each CPU channel
  that reaches the port plus the reset write); `space.writer_channels(machine)`.
- **target role**: the fetch/control reads: `opcode`, `operand`, `ptr_indirect` (the
  `(zp,X)`/`(zp),Y`/`JMP (ind)` pointer bytes), `ret_addr` (RTS/RTI pulls), `hw_vector`
  ($FFFA-$FFFF) and the machine's own roles (`bank_reg` for the banked port).
- **timing**: the lifter's assumption set: `pre_lift`, `earlier_call`, `same_call_earlier`,
  `same_insn` (a store or RMW modifying its own opcode/operand) and `async` (a write by an
  interrupt handler or a device).
- **mapping**: the machine's windows' names, `flat` first.

`space.cells(machine)` is the product.

## Feasibility

`feasible.decide(machine, cell)` decides every cell of the product by explicit *hard*
constraints only: the writer's reachable address set must meet the role's fetch region under
the mapping, a port writer changes the map rather than a byte, a device register is written
by the CPU alone, an interrupt is asynchronous, a machine without interrupt sources or devices
has no asynchronous writer. Each refuted cell records the first rule it fails as its proof
(`disjoint-address`, `unbankable-role`, `fetch-not-from-ram`, `interrupt-is-async`,
`device-reg-cpu-only`, `no-async-source`, ...). Soft assumptions are not encoded: the
classifier-closure test (below) would flag any feasible cell the oracle actually produces.

## Oracles

Labels come from jennings, never from the lifter's own templates.

- **CPU oracle** (`oracle.py`): each call runs on jennings' native core
  (`NativeMPU`/`NativeMemory`) with a write subscription and a traced pc stream. Memory is
  replayed from the observed writes; the shared classifier (`classify.py`) checks each
  instruction's fetched bytes and control reads (decoded from the pc stream, not the lifter)
  against the lift-time image and attributes each change to the store that made it. It labels
  runs of every machine with flat code.
- **Banked oracle** (`banked.py`): jennings' `MPU` (`jennings.devices.mpu6502`) runs over
  `BankedMemory`, which applies the bank map: ROM where paged in (writes reach the RAM under
  it), I/O registers in the I/O window, the port read through its direction bits. Its data
  accesses to I/O are logged; its instruction fetches are not. `BankedOracle.run` runs init
  and the calls from a sentinel, takes interrupts scripted at instruction counts (an IRQ waits
  while I is set) or one per frame of MPU cycles after the calls, classifies every fetch,
  push and port change with the same classifier, and records each call as
  [records](records.md) do. `run(..., index_frames=True)` indexes first-seen cells by frame.

## Generation

`deity_informant.smc.generate` combines parametric CPU synthesis
(`synth.witness(channel, role, timing)`: a placement solver, a per-channel writer gadget, a
per-role reader and a timing harness, assembled with jennings), banked witnesses
(`witnesses.py`: bank RAM under a ROM or the I/O window and fetch through another
configuration, or interrupts whose handlers patch code) and seeded SMC fuzzing of random
programs. A program is kept only when an oracle labels it with a new feature tuple, and a
witness that does not cleanly return is discarded; generation is deterministic and
progress-reported. A CPU program applies to every machine, a banked witness to the banked one
(`generate.applies`).

## Completeness checks (tests)

`tests/test_smc.py` asserts: (i) the derived axes classify every STORE/LOAD of all 256
opcodes and each machine's writers, so a new opcode or writer fails; (ii) every feasible cell
of each machine is witnessed by a corpus program or carries a lift/gap reason; (iii)
classifier closure: fuzzed programs produce only feasible cells; (iv) the generation coverage
reaches a fixpoint; plus that the CPU oracle module names jennings and not the lifter. The
corpus (`tests/smc_corpus.json`) and the expectation tables (`tests/smc_expect.json`, one per
shipped machine) are committed; regenerate with `python tools/smcgen.py`.

## Lift outcomes and the gap table

Each CPU corpus program is lifted (`wholeprog.lift`) and differentially checked against the
reference, classified `exact_nodeopt`, `exact_deopt`, `inexact` or `not_runnable`; every CPU
witness lifts exactly. A banked witness whose cells only need banking is lifted through
`banked_map()` from the banked oracle's facts and checked call by call against its records
(`banked.lift_check`, `Program.check`); the banking witnesses lift exactly. Any other machine
cell's expected outcome is the reason the lifter cannot model it. Every non-exact cell is
marked `pytest.mark.xfail(strict=True)`, so a cell that starts lifting exactly XPASSes and
forces a table update.

### Lift-gap summary

| Lift reason | Meaning |
|---|---|
| `lift-no-interrupts` | an interrupt push writer, `async` timing, or a ROM vector role (ROM code reads the pointer on its interrupt path): the lifter models no interrupt between instructions. |
| `lift-no-dma` | a device writer or a device register role: the lifter models no DMA. |

Banking cells (a non-flat mapping, a `cpu_port` writer, a `bank_reg`/`hw_vector` role) carry
their lift outcome like flat CPU cells. Unwitnessed feasible cells additionally carry a gap
reason: `machine-not-synthesized` (a banking/interrupt cell the banked witnesses do not
individually place), `device-no-oracle` (a device no oracle models) and
`placement-not-synthesized` (a flat CPU cell the generator does not place, e.g. stack-page
code or SH* value aiming). A cell witnessed by several programs records `inexact` if any
witness is, else `exact_deopt` or `exact_nodeopt` from its exact witnesses, and a lift reason
only when no witness lifts.

## Generating play routines from lift inventories

For a certified program, collect the storage plan while translating. Use the same
arguments as a normal translation, including the device model for register groups.

```python
from deity_informant.cgen import infojson, inventory, translate

with inventory.collect():
    c, header, info = translate(*args, **kwargs)
infojson.write(info["inventory"], "build/target.json")
```

Each layout records emitted mutable storage and views. Count a row once when
its key equals its backing. Sizes describe the default C layout before linking.
Placed addresses describe the alternative external placement. Packed runs use
half-open intervals. The audit includes masks and packed search indexes, but
omits general constant tables, automatic locals and host storage.

The evidence spans all certified paths including synthetic paths. Each site
contains the PC, read or write, whether its access set contains several bytes,
and the addressing mode in the original image. A pointer fetch can account for
several bytes. Functions are direct identifier references in generated function
ASTs. Macro expansion and runtime dispatch can leave a backing without a direct
reference. Scratch means every certified path that reads a byte first stores it.
Unknown lifetime leaves persistence open. Roles annotate their source addresses.
A role somewhere in a block says nothing about its other bytes. Unclassified
lists both allocations and views lacking any role. The metric
`unclassified_fields` counts individual arrays without a role, including
members of a shared allocation. The `ssa_scratch` list identifies the original
addresses promoted to the register file. A value record returned from a helper
contributes `ssa/multi_result` to the coverage target and occupies no global
storage.

Certified accesses carry roles from SSA consumers and producers, including
selectors, predicates and I/O data. A machine stack view requires bounded
stack accesses. Read-only views retain their backing association. A write
through any view keeps the shared storage mutable. A classified allocation
can still have fields whose musical purpose is unknown.

Use the development dependencies, including pyelftools, and the C lift test
toolchain. The [storage target](../tests/fixtures/storage.json) contains only
signature strings. It requires no tune files. Repeat `--target` to combine
targets, inventories or full info files.

```sh
mkdir -p build
python -m deity_informant.smc.corpus --target tests/fixtures/storage.json --seed 42 --rounds 8 --adaptive 32 --minimize --require-coverage --out build/suite.json
python -m deity_informant.smc.corpus --replay build/suite.json --require-coverage --out build/check.json
```

### Choosing witnesses

The fixed progression introduces a timer, indexed state, offset tables, reversed
order, pointers, helpers, patched immediates and aliases. Random rounds combine
those operations and vary the step, initial state and destination. Each case
runs init followed by its declared play count. The harness checks compiled C
against the original assembled program.

After each adaptive trial the generator removes observed signatures from its
goals. It chooses the remaining design sharing the most signature terms with
the outstanding goals. The seed orders ties. Only actual lift evidence counts
toward coverage. Generation stops at full coverage, the additional trial budget
or exhaustion of the available designs. Unmatched combinations in `missing`
guide new designs. For example,

* `modes/region/scratch/indy+zp` suggests passing a zero-page pointer between
  helpers called from multiple sites.
* `io/group` exercises proven voice selectors. A table of byte offsets tests
  whether the lift can recover a selector from its index.
* `ssa/scratch` and `ssa/multi_result` exercise temporaries that cross calls
  and helpers returning several live values.
* A mixed block with counters, flags, latches and sweeps suggests interleaving
  these updates with scratch and varying which addresses a pointer spans.

`history` records which targets each trial added. `source_bytes` measures
assembled instructions and data. By default the suite retains the first case
for each new observed signature. With `--minimize` it selects cases covering
the most remaining matched targets, preferring smaller programs on ties.
It also protects an observed `operand/unlifted` signature. It removes redundant
cases and tries deleting standalone hardware stores while preserving at least
one output and all required signatures across the suite. Each deletion must
pass a fresh lift and replay. This is a local reduction over generated output
stores. It makes no claim of globally minimal machine code. The features
describe the parent recipe. The saved assembly is authoritative.

### Checking regressions

Replay assembles the saved source at its recorded origin and checks every
signature per witness. Failed trials retain their input and error for replay.
An execution failure or changed signatures give a nonzero exit. Missing targets
also fail with `--require-coverage`. Review intentional signature changes before
replacing a baseline. Matching signatures alone cannot establish equivalence
on programs outside the suite.

`inventory.metrics` counts mutable physical globals and bytes, allocations with
no known role, distinct physical addresses with role evidence, remaining SMC
operands and I/O sites. `text_bytes` sums executable ELF sections of the
uninstrumented GCC host object. `block_visits` counts GCC trace-pc callbacks
during a second checked replay of init and all plays. Only the lifted code is
instrumented. These measurements depend on compiler, flags and host architecture.
They cannot predict exact 6502 cycles or target binary size. Replay reports
signed changes under `deltas` when both versions have a measurement.

The separate `test_device_operand` exercise documents a known translation
failure for an indexed store that alternates between an immediate operand and
a device. It uses a strict expected failure for `UnexpressedCell`. Keep it
separate from the successfully translated witnesses so fixes and different
exceptions both trigger review.

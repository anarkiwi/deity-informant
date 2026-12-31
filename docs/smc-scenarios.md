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

- **writer x channel**: every opcode's P-Code template (`deity_informant_6502.isa.lift`) is
  scanned for STORE micro-ops; each store's effective-address dataflow is walked to classify
  its channel (`zp`, `zp_indexed_wrap`, `abs`, `abs_indexed`, `indirect`, `sp_rel`,
  `unstable_high` for the SHA/SHX/SHY/TAS high-byte AND) and its RMW flag
  (`deity_informant_6502.isa.is_rmw`). The machine adds its writers (`Machine.writers`): the interrupt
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

## Generating play routines from certified accesses

The synthetic play corpus checks C translations with the
[replay harness](cgen.md). Install the development dependencies, including
pyelftools, the native extension and the C toolchain. Generate a baseline,
then replay the retained programs.

```sh
mkdir -p build
python -m deity_informant.smc.corpus --seed 42 --out build/suite.json
python -m deity_informant.smc.corpus --replay build/suite.json --require-coverage --out build/check.json
```

Use the [batch controls](lift-quality.md#batch-controls) to bound concurrent
lifts. Generation and replay consume results in input order so signature
selection is reproducible. Target-directed variants and witness reductions
run sequentially because each trial depends on preceding observations.

A case contains assembly, its origin, the generation features and the number
of play calls. The generator runs init with an accumulator of zero and
certifies play from the resulting state for that call count. It compiles
the lift with GCC and compares volatile writes, in order, with the reference
execution. A second replay checks the instrumented build.

### Reading signatures

Schema 3 stores each retained case's measurements and signatures under
`retained[].evidence`. Generate a fresh baseline for this schema. Replay
rejects files from earlier schemas.

Each nonempty certified data access contributes a signature of the form
`direction/targets/modes/span`. The targets are `ram`, `io`, `opcode` or
`operand`. The modes describe the opcodes at the instruction address.
A plus sign joins alternatives in sorted order. The span is `fixed` for
one address and `multi-address` for several. An indirect read can include
both pointer bytes and the data it selects.

| Signature | Evidence |
|---|---|
| `write/io/absy/multi-address` | One absolute Y-indexed write reaches several device addresses. |
| `write/io+operand/absx/multi-address` | One X-indexed store can write a device or a patched operand. |
| `smc/opcode` | A byte in the proof's fetch set is an executed instruction start. |
| `smc/operand` | A byte in the fetch set lies outside the executed starts. |

Machine access signatures describe the certified program. Additional
signatures record the storage, register accesses and recovered values of
the compiled program. For example, `operand/scalars` denotes promotion,
`operand/unlifted` records residual memory uses and
`semantic/tables/recovered` requires both storage and a mapped output
location. See the [storage inventory](portable-inventory.md) for the
underlying records.

### Choosing witnesses

The fixed progression introduces a timer, indexed state, offset tables,
reversed order, pointers, helpers, patched immediates and aliases.
`--rounds N` adds seeded combinations. By default the suite retains the
first case contributing each new signature.

Pass a target file containing a `signatures` list. A previous suite also
works. Repeat `--target` to combine targets.

```sh
printf '%s\n' '{"signatures":["smc/operand","smc/opcode"]}' > build/target.json
python -m deity_informant.smc.corpus --target build/target.json --seed 42 \
    --adaptive 32 --minimize --require-coverage --out build/focused.json
```

After each adaptive trial the generator removes observed signatures from its
goals. It chooses the remaining design sharing the most terms with outstanding
goals. The seed orders ties. Generation stops at full coverage, the trial
budget or exhaustion of the available designs. Inspect `history` for new
matches and `missing` for uncovered goals.

`--minimize` first selects cases covering the most remaining matched targets,
preferring smaller assembled programs on ties. It also protects observed
`smc/operand` and `smc/opcode` signatures. It then removes redundant cases
and tries deleting standalone hardware stores while preserving at least one
output and the required signatures across the suite. Each deletion must
pass a fresh lift and replay. The saved assembly is authoritative.

### Checking regressions

Replay assembles each retained case at its original address and compares
its signature set with the baseline. It also retries failed inputs. An
execution failure or changed signatures give a nonzero exit. Missing targets
also fail with `--require-coverage`. For metrics present in both runs,
`deltas` reports the new value minus the baseline.

| Field under `evidence.metrics` | Measurement |
|---|---|
| `plays` | Number of play calls following init |
| `executed_instructions` | Distinct executed instruction addresses in the play proof |
| `io_sites`, `raw_io_sites` | Emitted device accesses and the subset without a recognized form |
| `fragmented_words`, `unresolved_table_reads`, `unresolved_cursors` | Considered sites minus recovered sites for each category |
| `position_reads`, `cursor_steps` | Position reads and the subset with a proven step |
| `mutable_globals`, `mutable_bytes` | Writable allocations and physical bytes, counting each backing object once |
| `unclassified_globals`, `unclassified_fields` | Physical allocations and individual fields without a role. See [scalar names](quality-structure.md#scalar-global-names) for unresolved globals inside grouped storage |
| `unknown_access`, `unbounded`, `overruns`, `unmirrored` | Unknown access flag, unbounded accesses, store overruns and write sites with overlapping independent storage |
| `certified_io_sites` | Distinct instruction addresses accessing the volatile range |
| `smc_opcodes`, `smc_operands` | Byte counts for the two fetch classifications above |
| `unlifted_smc_operands` | Distinct mutable operand bytes retained in memory outside promoted scalars and fields. See `evidence.smc.promotion` for the breakdown. |
| `memory_regions`, `memory_bytes` | Count and total inclusive length of the lift's memory intervals |
| `text_bytes` | Sum of executable ELF sections of the uninstrumented GCC object |
| `block_visits` | GCC trace-pc callbacks in the instrumented lift during init and all play calls |

`evidence.io_addresses` lists the actual device addresses. `evidence.smc`
lists the classified bytes and `evidence.memory` maps allocations to their
inclusive intervals. Memory totals include gaps within an interval.
The host measurements depend on compiler, flags and architecture.
[MLIR experiments](mlir-experiments.md) can also collect `cpu_ns` for an
uninstrumented sequence of play calls, excluding init.

Use the [lift quality scorecard](lift-quality.md) for paired distributions,
live RAM checks, branch coverage, semantic detail and generated C structure.

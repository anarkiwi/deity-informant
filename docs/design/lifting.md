# Lifting and the IR contract seam

This covers the native NMOS lift and the `Program` record that every later
stage reads. The algorithms of the native lift are described at length in
[wholeprog.md](../wholeprog.md) and the crate layout in
[native.md](../native.md); this document covers the boundaries, the types that
cross them, and what the code assumes. The provider-generic path is in
[flat-backend.md](flat-backend.md).

## Responsibility

| Unit | Owns |
|---|---|
| `crates/di-lift` (10,404 lines of Rust) | Whole-program lifting of 6502/6510 code to optimized, executable P-Code: functions, guards, deopts, folding of copies, a P-Code executor and a Cranelift JIT |
| `crates/di-py` | The PyO3 extension `deity_informant._native`: `lift_program`, `lift_many`, `reference_call`, `LiftSession` |
| `deity_informant/wholeprog.py` | Typed arguments (`Runs`, `Host`, `Options`), lowering them to canonical order, and the call into `_native` |
| `deity_informant/cgen/program.py` | The static lift of one program: evidence in, two native lifts around the memory model, a `Program` out |

Discovery (which bytes are code, computed transfers, value sets, banking) is
not in DI's crates. `crates/di-lift/src/lib.rs` re-exports
`di_analysis::nmos::discovery`, which lives in `deity-informant-analysis`
behind its `nmos` feature.

## Inputs and outputs

`wholeprog.lift(image, entries, volatile=(), facts=None, *, runs=None, host=None, options=None, **legacy)`
(`deity_informant/wholeprog.py:172`):

| Argument | Type | Meaning |
|---|---|---|
| `image` | 65,536 bytes | Memory at entry |
| `entries` | `[(pc, name)]` or entry specs | Where calls start |
| `volatile` | `[(lo, hi)]` | Addresses answered by a device |
| `facts` | mapping | Computed-jump targets |
| `runs` | `Runs` (`wholeprog.py:71`) | Certified evidence: `ran`, `ran_edges`, `unreachable`, `ran_accesses`, `ran_data`, `ran_states`, `ran_fetches`, `guarded`, `fields`, `unproven`, `proving` |
| `host` | `Host` (`:115`) | Bank map, entry SP, loaded range, free bytes per start, device model, held bytes |
| `options` | `Options` (`:145`) | `optimize`, `cycles`, `fold`, `sensitive`, `checked`, `backend` |

The keyword arguments that predate the three dataclasses are still accepted:
`grouped` (`wholeprog.py:156`) sorts flat keywords into the dataclasses and
rejects a mix. The return value is the native `Program` object: `functions` (a
list of dicts holding blocks of P-Code op tuples), `starts`, `code`, `jumps`,
`sets`, `bounds`, `regs`, `reach`, `proven`, `bounded`, `addr_sets`, `bases`,
`data`, `ptr_sets`, `opcodes`, `held`, `written`, `classes`, `class_run`.

`cgen.program.lift` (`deity_informant/cgen/program.py:185`) returns
`program.Program` (`:65`), a mutable dataclass. Five fields are set by its
constructor; the rest are assigned afterwards (`program.py:381`–`:400`),
including nine fact tables copied by name with `vars(p).update(_raw(prog))`
(`:383`, names in `_FACTS`, `:163`). `cgen.translate` assigns three more after
`lift` returns (`cgen/__init__.py:146`).

## Key algorithm: two lifts around the memory model

`program.lift` runs in this order (`program.py:338`–`:375`):

1. Gather start states and split the bytes that differ between them
   (`gather`, `_together`).
2. Resolve RAM below devices from the proof (`underlay.flat`,
   `underlay.below`). See [adapters.md](adapters.md#underlay).
3. First native lift, along the certified runs.
4. Ask `deity_informant_analysis.ranges` for index ranges over the lifted
   functions, then ask the memory adapter for a table layout
   (`layout_of`, using `memory_adapter.extents.layout` or `declared`).
5. Evaluate synthetic facts against that layout and join them with the
   certified facts (`synth.join`).
6. Derive `dead` branch sides, `guarded` stores (overrunning stores by PC),
   `fields`, and start-state bytes that only one run reads.
7. Second native lift if any of those changed the inputs
   (`changed or fields`, `program.py:374`).

Soundness conditions, as the code has them:

- A deopt guards every assumption. An instruction outside `ran` is lifted as a
  deopt of kind `unrun`; an untaken branch arm likewise unless `unreachable`
  holds it. The C is then correct for any input, and fast for inputs like the
  evidence. This is the property [certified.md](../certified.md) relies on.
- `under` needs `proof` and declared `tables` need `proof`; both raise
  `ValueError` otherwise (`program.py:220`, `:222`).
- The second lift reuses nothing from the first when inputs changed
  (`session = None`, `program.py:373`), so the two lifts cannot disagree about
  state, at the cost of doing the work twice.

What the code does not establish: that the layout computed from the first
lift is still the layout the second lift implies. The layout is not recomputed
after the second lift (`p.extents, p.ranges = layout, code`,
`program.py:398`). *Inferred*: this is sound only if guarding overrunning
stores and restricting folds by field cannot enlarge any access set, which is
plausible (both only remove behaviour from the fast path) but is not asserted
or tested as an invariant that I could find.

## Invariants

- Addresses are 16 bits and memory is one 65,536-byte space. This is not a
  parameter: `Host(entry_sp=emit.ENTRY_REGS[3])`, `np.zeros(0x10000)`, and
  `ENCODING["JMP", "abs"]` are written into `program.py` and its callers.
- `Program.funcs[j]` is named `f{j}` in MLIR (`cgen/emit.py:489`,
  `cgen/rendering.py:164`). The index in the ranked function list is the
  function's identity for every later stage.
- Entry registers are `A`, `X`, `Y`, `SP` in `emit.ENTRY_REGS` order and the
  decimal flag is clear at entry (`program.py`, `layout_of`: `decimal=False`).

## The IR contract seam

`deity-informant-ir` defines the records that were meant to be the seam between
CPU semantics and everything else: `Provider`, `Instruction`, `Op`, `Value`,
`Access`, `Site`, `Snapshot`, and a reference interpreter
(`deity_informant_ir/provider.py`, `reference.py`, contract version
`VERSION = 1`). A provider declares `name`, `register_bytes`, `fetch_bytes`,
`address_bits` (8, 16, 24, 32 or 64) and implements `effects(site, data)`.

In DI the seam is used by the flat backend only. The native pipeline does not
go through `Provider`:

| Native pipeline needs | Where it gets it |
|---|---|
| Instruction semantics | Rust crate `deity-informant-6502` (`di-pcode`), linked into `_native` |
| Opcode forms, addressing, register names, call layout | `deity_informant_6502.isa`, `.call_layout`, imported by 33 DI modules |
| Data flow, ranges, roles | `deity_informant_analysis.flow`, `.ranges`, imported by 19 DI modules |
| IR records | `deity_informant_ir` is imported by `memory_adapter/extents.py` for access identities, and nowhere else on this path |

So the seam exists twice: as a Python contract that five providers implement
and one backend consumes, and as a Rust crate dependency that only the NMOS
provider offers. Extending the native pipeline to a second CPU is not a matter
of adding a provider; see [review.md](review.md#f2-two-pipelines-one-name).

### Version pins across the seam

| Dependency | Python requirement (`pyproject.toml`) | Rust pin (`Cargo.toml`, `crates/di-lift/Cargo.toml`) | Sibling `main` |
|---|---|---|---|
| `deity-informant-ir` | `>=0.1.4,<0.2` | tag `v0.1.0` | 0.1.5 |
| `deity-informant-6502` | `>=0.2.3,<0.3` | tag `v0.2.1` | 0.2.5 |
| `deity-informant-analysis` | `[nmos]>=0.2.1,<0.3` | tag `v0.2.1` | 0.2.3 |

One process therefore holds two builds of the NMOS instruction semantics: the
Rust one compiled into `_native` at 0.2.1, and the Python wheel at 0.2.3 or
later with its own native binding. The Rust source of `deity-informant-ir`
differs between `v0.1.0` and `main` by 14 insertions and 4 deletions in three
files. The difference for the 6502 and analysis crates could not be measured:
the tagged commits were not present in the local clones.

## Extension points

- `Host.devices` takes a `retrochipmap.Model`, lowered by
  `deity_informant/devices.py`.
- `Options.backend` selects `"jit"` or `"interp"` for the native executor.
- `wholeprog._observer` is a context variable through which `cgen.planner` and
  `tools/analysis_snapshot.py` capture stage inputs. It is private by name and
  read from `cgen/program.py:337`.
- A new CPU has no extension point on this path.

## Known limits

- NMOS only, 16-bit addresses only, one flat address space plus the 6510 port
  through `underlay`.
- `Program` has no constructor that establishes its invariants; a `Program`
  mid-construction and a complete one have the same type.
- `program.py` reaches into `wholeprog` privates (`_observer`,
  `_native_or_raise`, `:182`, `:337`).
- The [limitations](../wholeprog.md#limitations) section of the reference lists
  what the native lift itself refuses.

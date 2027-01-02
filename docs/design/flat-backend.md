# Flat backend

The flat backend lifts any `deity_informant_ir.Provider` to a guarded MLIR
module and compiles it to C99. Its use and the provider contract it relies on
are documented in [instruction-programs.md](../instruction-programs.md); this
document covers its design and its relation to the native pipeline.

## Responsibility

| Module | Lines | Owns |
|---|---|---|
| `deity_informant/portable.py` | 271 | `Program`: a cache of decoded instruction variants keyed by PC and exact fetched bytes; discovery along direct edges; Python execution; `Batch` for IR batch evidence |
| `deity_informant/portable_mlir.py` | 442 | Lowering each variant to integer MLIR inside `@di_step`, and the driver `@di_run` |
| `deity_informant/portable_replay.py` | 90 | Compiling that MLIR through `deity_informant_emitc.emit` and running it through `ctypes` |
| `deity_informant/integer_ops.py` | 17 | Operation names shared with `cgen/emit.py` |
| `deity_informant/shared.py` | 40 | Building and unloading a C translation unit |

## Inputs and outputs

| Step | Input | Output |
|---|---|---|
| `Program(provider, memory_bytes=None, volatile=())` (`portable.py:79`) | Provider class or instance | Empty cache; `modulus = 1 << address_bits`, `size`, `volatile` ranges |
| `.discover(memory, entries, stops=())` (`:122`) | Image of `size` bytes | `ir.Graph(revision, instructions, edges)` |
| `.run(memory, registers, entry, stop, limit=, inputs=, discover=, observe=)` (`:163`) | State and a scripted port input stream | `ir.reference.Result(pc, registers, memory, ports, steps)` |
| `.mlir()` (`:188`) | The current cache | MLIR text: `@ram`, `@regs`, `@port_read`, `@port_write`, `@di_step`, `@di_run` |
| `portable_replay.compiled(program)` (`portable_replay.py:78`) | `Program` | A runner with the same `run` signature over the compiled C |

`@di_run(entry, stop, fuel)` returns the number of completed instructions, or
`-1` when fuel runs out, or `-2` when it reaches an instruction that is not in
the cache or whose bytes differ (`portable_mlir.py:415`). The Python side maps
those to `TimeoutError` and `Unlifted` (`portable_replay.py`, `_Native.run`).

## Invariants

- An instruction is identified by its PC and the exact bytes it was decoded
  from. `Program._at` (`portable.py:109`) compares the current memory window
  with each cached variant and refuses (`Unlifted`) unless discovery is
  allowed.
- The emitted C checks the same bytes before running a variant's effects:
  `@di_step` switches on PC, then each variant compares its fetched bytes
  (`portable_mlir.py`, `_Body.guarded`). Self-modifying code is therefore sound
  by construction: code never seen deopts, it does not run stale effects.
- Address widths of 8, 16 and 24 bits are supported; the provider contract
  allows 32 and 64, which `Program.__init__` rejects (`portable.py:93`).
- `portable_mlir.address_type` (`:320`) uses `i16` up to 64 KiB and `i32`
  above.

## Key algorithm: variant merging

Variants of one instruction that differ only in an operand field become one
variant that reads the field from RAM (`portable_mlir.py:32`, `_merge`). The
provider's `origins` on constant values say which fetched bytes an operand
came from. Soundness condition: two variants merge only when the decoded
operations are identical except for constants whose origins are the differing
bytes. This is checked structurally, not by pattern.

## What the flat backend does not do

Compared with the native pipeline the flat backend has:

- no function recovery: everything is one `@di_step` with a switch;
- no optimization: `portable_replay.compiled` passes `program.mlir()` directly
  to `emit` with default options, and `llvm_irbridge` is not imported by any of
  the three modules;
- no storage recovery: memory is `ram[]`, registers are `regs[]`;
- no names beyond the six symbols above;
- no use of certified facts, the memory model or `underlay`.

It does have two things the native pipeline lacks: it is CPU-neutral, and it is
small enough to read in one sitting.

## Extension points

- Any provider that passes `deity_informant_ir.testing.conform`.
- `volatile` ranges and `memory_bytes` describe the machine.
- `observe` receives each access and transfer under its site, which
  [machine profiles](../machine-profiles.md#observing-a-flat-program) use.

## Known limits

- One step per instruction through a switch; performance and readability are
  those of an interpreter with pre-decoded instructions.
- The static graph leaves indirect destinations, returns and multi-variant
  sites unresolved (`portable.py:140`, `graph`).
- `wholeprog.py:21` re-exports `portable.Program` as `PortableProgram`, so the
  flat backend is reachable from the module whose docstring is "Whole-program
  lifting to optimized, executable P-Code (native …)". Only two tests use that
  alias.
- The name. See [the terms](README.md#terms-used-here) and
  [review.md](review.md#f2-two-pipelines-one-name).

# deity-informant

Deity Informant (DI) is a stack for analyzing and translating machine code.
CPU providers describe instructions in a [shared intermediate representation](https://github.com/anarkiwi/deity-informant-ir)
so different architectures can use the same graph and dataflow algorithms.

| CPU | Provider | Stack support |
|---|---|---|
| NMOS 6502 and 6510 | [deity-informant-6502](https://github.com/anarkiwi/deity-informant-6502) | Instruction effects, reference execution, whole-program lifting, replay and C99 generation |
| Z80 | [deity-informant-z80](https://github.com/anarkiwi/deity-informant-z80) | [Flat program lifting, replay and C99 generation](docs/instruction-programs.md), register aliases and ordered port I/O |
| 6809 | [deity-informant-6809](https://github.com/anarkiwi/deity-informant-6809) | [Flat program lifting, replay and C99 generation](docs/instruction-programs.md), memory-mapped devices |
| 68000 | [deity-informant-68000](https://github.com/anarkiwi/deity-informant-68000) | [Flat program lifting, replay and C99 generation](docs/instruction-programs.md), 24-bit addresses, memory-mapped devices |
| Z-machine | [deity-informant-zcode](https://github.com/anarkiwi/deity-informant-zcode) | [Flat program lifting, replay and C99 generation](docs/instruction-programs.md#lift-a-z-machine-story), scripted input |

The [flat program backend](docs/instruction-programs.md) consumes instruction
effects from each provider. The native NMOS 6502/6510 backend also supports
whole-program optimization and certified run facts. Both use
[EmitC](https://github.com/anarkiwi/deity-informant-emitc) for C99 output.
See the [stack guide](docs/stack.md#cpu-support) for provider limits.

## Install the NMOS lifter

```bash
pip install deity-informant
pip install "deity-informant[disasm]"       # disasm and pcode commands
pip install "deity-informant[quality]"      # C structure and ELF measurements of the smc scorecard
pip install -e ".[dev,disasm,quality]" && maturin develop --profile dev-release   # from a checkout, with the native extension
```

Optimized NMOS C generation requires the native extension and LLVM 22. Put `mlir-opt` on `PATH`
and follow the [toolchain setup](docs/cgen.md).

## Use

[Machine profiles](docs/machine-profiles.md) from [retrochipmap](https://github.com/anarkiwi/retrochipmap)
name device accesses.

```bash
deity-informant disasm IMAGE --org 0x1000    # illegal-aware disassembly; see docs/lifter.md
python -m deity_informant.cgen prog.bin --org 0x1000 --entry 0x1003:tick --volatile 0xC000-0xC020 -o prog.c
```

```python
from pathlib import Path
from deity_informant import cgen

program = Path("prog.bin").read_bytes()
image = bytearray(65536)
image[0x1000 : 0x1000 + len(program)] = program
c, h, info = cgen.translate(
    image,
    [(0x1003, "tick")],
    volatile=[(0xC000, 0xC020)],
    translation=cgen.Translation(loaded=(0x1000, 0x1000 + len(program))),
    output=cgen.Output(header="prog.h"),
)
```

## Components

The [design documents](docs/design/README.md) describe each subsystem and review the design.

| Component | What it is | Doc |
|---|---|---|
| `cli`, `sleigh/` | console script and SLEIGH overlay over deity-informant-6502's instruction lifter (`deity_informant_6502.isa`), VM and SLEIGH module | [lifter](docs/lifter.md) |
| `crates/`, `_native` | whole-program lifting and replay over deity-informant-6502's P-Code IR | [native](docs/native.md) |
| `ay`, `tools/ay_lift.py` | ZX Spectrum AY music files, a song lifted to C and replayed over its length | [instruction programs](docs/instruction-programs.md#lift-ay-music) |
| `tools/vectrex_lift.py` | Vectrex cartridges lifted to C with the system ROM and replayed by frame | [instruction programs](docs/instruction-programs.md#lift-a-vectrex-cartridge) |
| `sndh`, `tools/sndh_lift.py` | Atari ST SNDH music files, a tune lifted to C and replayed over its length | [instruction programs](docs/instruction-programs.md#lift-sndh-music) |
| `portable`, `portable_replay` | Flat instruction programs, IR observations, MLIR and C99 replay | [instruction programs](docs/instruction-programs.md) |
| `wholeprog` | whole-program lifting to native code | [wholeprog](docs/wholeprog.md) |
| `records` | machine call records a lift is checked against | [records](docs/records.md) |
| `cgen/` | machine code to executable MLIR and C99 | [cgen](docs/cgen.md) |
| `cgen.planner` | capture and inspect the MLIR modules passed to the standalone compiler | [planner](docs/planner.md) |
| `cgen.Translation` | the certified and synthetic run facts (deity-informant-evidence's) the C generator is given | [certified](docs/certified.md) |
| `underlay` | which accesses reach a device and which the RAM below it, by a bank port | [underlay](docs/underlay.md) |
| `cgen.arithmetic` | byte arithmetic joined by a carry as word arithmetic | [arithmetic](docs/arithmetic.md) |
| `cgen.folds`, `tools/folds.py` | why copies folded or not, and the fact behind each difference | [folds](docs/folds.md) |
| `cgen.harness` | compiling a translation with a host harness and replaying it against the reference | [cgen](docs/cgen.md) |
| `layout_check`, `cgen.layout_harness`, `portable_layout`, `tools/layout_sweep.py` | checking that generated C keeps every byte where the program has it | [layout check](docs/layout-check.md) |
| `tools/pcode2mlir.py` and others | a lift as C, MLIR and structured C | [structured](docs/structured.md) |
| `smc/` | self-modifying code scenarios, machine descriptions and oracles | [smc-scenarios](docs/smc-scenarios.md) |

## Tests

```bash
pytest tests/ -n auto --dist=worksteal --cov=deity_informant --cov-fail-under=85
```

Lint, the native build and the test guards are in [testing](docs/testing.md).

## References

Illegal-opcode semantics and cycles: "No More Secrets — NMOS 6510 Unintended Opcodes"
([csdb.dk/release/?id=258111](https://csdb.dk/release/?id=258111)).

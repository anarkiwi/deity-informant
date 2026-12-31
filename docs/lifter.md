# Lifter, VM and SLEIGH

The [6502 provider](https://github.com/anarkiwi/deity-informant-6502) supplies
the instruction lifter, opcode table, P-Code VM and SLEIGH module, including
the 105 documented illegal opcodes. DI adds 6510 self-modification support.
Jennings supplies the assembler and native execution core. Dejennings supplies
the disassembler. Hosts supply the memory map, devices and interrupt sources.

## Lifter

`deity_informant_6502.isa`:

- `lift(mem, pc)` gives `{"ops", "len", "cyc", "pen", "ctrl", "prov", "stk"}`, the raw P-Code
  of one instruction;
- `template(op)` gives `Template(ops, prov, len, cyc, ctrl, pen)`, one opcode's P-Code with its
  operand-bound constants;
- `pack_status`/`unpack_status` convert between the register file's flags and P.

The templates' source, deity-informant-6502's `tools/lifter.py`, and their generation are described in
deity-informant-6502's [isa](https://github.com/anarkiwi/deity-informant-6502/blob/main/docs/provider.md). The Rust
build is [native](native.md).

## VM

`deity_informant_6502.vm`: `PcodeVM` interprets P-Code over a flat 64 KiB image: every access
goes to `mem` through `_rd`/`_wr`, which a subclass (or a `mem` object with its own
`__getitem__`/`__setitem__`) turns into a machine's memory map and devices. The drivers are
`run_sub`, `run_irq` and `run_irq_driven`; the handler is fixed, or resolved per entry through
`vector(addr)`.

`PcodeVM.dummies` (default set) makes the throw-away reads and a read-modify-write's dummy
write. A machine that places them on its own cycles clears it, so the bus sees each once.

```python
from deity_informant_6502.isa import lift
from deity_informant_6502.vm import PcodeVM, run_sub

vm = PcodeVM(mem)
run_sub(vm, entry, {}, lift)   # execute a subroutine to its RTS
```

`deity_informant/hello_world.py` is a 33-byte program using `LAX`/`ISC` and
self-modifying code: the fixture of the VM and Ghidra tests.

## Command line

Install `deity-informant[disasm]` to use `disasm` and `pcode`. These commands use dejennings, which installs Vagrant Moses.

```bash
deity-informant disasm IMAGE [--org ADDR] [--start ADDR] [--count N]   # illegal-aware disassembly
deity-informant pcode  IMAGE --at ADDR [--org ADDR]                    # raw P-Code for one instruction
deity-informant emit-sleigh [-o DIR] [--magic 0xEE] [--volatile START-END]  # build/install the SLEIGH module
```

## SLEIGH and Ghidra

The 6510 SLEIGH module is deity-informant-6502's (`deity_informant_6502.sleigh`, its docs/sleigh.md).
`deity_informant/sleigh/` layers deity-informant's self-modifying-code constructors on it:

- `smc.py`: the SMC context and overlay constructors. Its stack accesses use the module's
  `push8`/`pull8`, and its `JMP (ind)` reads its pointer within one page, as the module does.
  `tests/test_smc_sleigh.py` translates each opcode with pypcode under every context bit and
  runs it against deity-informant-6502's templates. The only disagreement it allows is the module's
  documented address-high page cross;
- `build.py`: deity-informant-6502's build with them included;
- `pypcode_context()`: a loaded pypcode `Context` for the 6510.

```bash
deity-informant emit-sleigh -o "$GHIDRA_INSTALL_DIR/Ghidra/Processors/6510/data/languages"
```

This resolves the stock `6502.slaspec` and SLEIGH compiler from `$GHIDRA_INSTALL_DIR` or a
`pypcode` install; deity-informant-6502 patches the stock spec to the hardware's stack, return
addresses, pointers, pushed B bit and `SBC` borrow. The module's processor spec declares no volatile memory: each `--volatile
START-END` (inclusive, repeatable) adds a `<volatile>` range, a machine's I/O, to the installed
`6510.pspec`. Import an image as Raw Binary, language `6510:LE:16:default`.

`ghidra/6510/headless/` holds the headless Ghidra integration test (LAX/ISC decode). Run it
with:

```bash
docker build -f Dockerfile.ghidra -t di-ghidra . && docker run --rm di-ghidra
```

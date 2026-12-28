# deity-informant

An NMOS 6510 toolkit on cloudchaymber's P-Code, which covers every documented illegal opcode
and comes with its VM and SLEIGH module for Ghidra. It also lifts whole programs to native code, and
translates 6502 machine code to structured C99, checked against a reference interpreter.
It builds on [jennings](https://github.com/anarkiwi/jennings) (emulator, assembler),
[cloudchaymber](https://github.com/anarkiwi/cloudchaymber) (P-Code semantics, VM, dataflow),
[awhbitahl](https://github.com/anarkiwi/awhbitahl) (orbit and certified run facts) and
[darc-cyty](https://github.com/anarkiwi/darc-cyty) (table extents and overruns, [extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md)).
How the libraries connect, and the rules each follows: [stack](docs/stack.md).

## Install

```bash
pip install deity-informant                  # from PyPI
pip install -e ".[dev]" && maturin develop --profile dev-release   # from a checkout, with the native extension
```

C generation needs the native extension and either Docker or the [local LLVM 22 tools](docs/cgen.md#llvm-tools).

## Use

```bash
deity-informant disasm IMAGE --org 0x1000    # illegal-aware disassembly; see docs/lifter.md
python -m deity_informant.cgen prog.bin --org 0x1000 --entry 0x1003:tick --volatile 0xC000-0xC020 -o prog.c
```

```python
from deity_informant import cgen

c, h, info = cgen.translate(image, [(0x1003, "tick")], volatile=[(0xC000, 0xC020)])
```

## Components

| Component | What it is | Doc |
|---|---|---|
| `cli`, `sleigh/` | console script and SLEIGH overlay over cloudchaymber's instruction lifter (`cloudchaymber.isa`), VM and SLEIGH module | [lifter](docs/lifter.md) |
| `crates/`, `_native` | the whole-program lifter and the Python binding of cloudchaymber's P-Code IR | [native](docs/native.md) |
| `wholeprog` | whole-program lifting to native code | [wholeprog](docs/wholeprog.md) |
| `records` | machine call records a lift is checked against | [records](docs/records.md) |
| `cgen/` | machine code as structured C99 | [cgen](docs/cgen.md) |
| `cgen` `proof`, `synthetic` | the certified and synthetic run facts (awhbitahl's) the C generator is given | [certified](docs/certified.md) |
| `underlay` | which accesses reach a device and which the RAM below it, by a bank port | [underlay](docs/underlay.md) |
| `cgen.arithmetic` | byte arithmetic joined by a carry as word arithmetic | [arithmetic](docs/arithmetic.md) |
| `cgen.folds`, `tools/folds.py` | why copies folded or not, and the fact behind each difference | [folds](docs/folds.md) |
| `cgen.harness` | compiling a translation with a host harness and replaying it against the reference | [cgen](docs/cgen.md#validation) |
| `tools/pcode2c.py` and others | a lift as C, MLIR and structured C | [structured](docs/structured.md) |
| `smc/` | self-modifying code scenarios, machine descriptions and oracles | [smc-scenarios](docs/smc-scenarios.md) |

## Tests

```bash
pytest tests/ -n auto --cov=deity_informant --cov-fail-under=85
```

Lint, the native build and the test guards are in [testing](docs/testing.md).

## References

Illegal-opcode semantics and cycles: "No More Secrets — NMOS 6510 Unintended Opcodes"
([csdb.dk/release/?id=258111](https://csdb.dk/release/?id=258111)).

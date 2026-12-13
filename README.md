# deity-informant

An NMOS 6510 toolkit. It has a 6510 to P-Code lifter with every documented illegal opcode, a
P-Code VM, and a SLEIGH module for Ghidra. It also lifts whole programs to native code, and
translates 6502 machine code to structured C99, checked against a reference interpreter.

## Install

```bash
pip install deity-informant                  # from PyPI
pip install -e ".[dev]" && maturin develop --profile dev-release   # from a checkout, with the native extension
```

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
| `lifter`, `vm`, `cli`, `sleigh/` | instruction lifter, P-Code VM, console script, SLEIGH module | [lifter](docs/lifter.md) |
| `crates/`, `_native` | Rust P-Code IR and reference interpreter | [native](docs/native.md) |
| `wholeprog`, `trace` | whole-program lifting to native code | [wholeprog](docs/wholeprog.md) |
| `records` | machine call records a lift is checked against | [records](docs/records.md) |
| `cgen/` | machine code as structured C99 | [cgen](docs/cgen.md) |
| `cgen.facts`, `runfacts`, `initruns` | run facts the C generator is given, their producer, and the start states and provenance of an init's runs | [certified](docs/certified.md) |
| `cgen.harness` | compiling a translation with a host harness and replaying it against the reference | [cgen](docs/cgen.md#validation) |
| `extents`, `ranges` | table extents and overruns from run facts; index ranges from the code | [extents](docs/extents.md) |
| `flow/` | the dataflow framework: opcode semantics from P-Code, lattices, graphs, solver, memory oracles | [flow](docs/flow.md) |
| `layout` | memory layout recovery | [layout](docs/layout.md) |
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

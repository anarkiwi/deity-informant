"""Flat lifting with 24 address bits and RAM in the first part of the address space."""

from importlib import import_module
import shutil

import pytest

from deity_informant.portable import Program, Unlifted
from deity_informant.portable_replay import compiled

RAM = 0x4000
ENTRY, PATCHED, STOP = 0x1000, 0x100E, 0x101E
#: LEA $FFFF8800,A0; MOVE.W #$700,(A0); loop: MOVE.W (A0),D1; MOVE.W #$1234,$2000;
#: ADDQ.W #1,PATCHED; DBF D0,loop
CODE = "41f9 ffff8800 30bc 0700 3210 33fc 1234 00002000 5279 0000100e 51c8 ffee 4e71"


def _program(**options):
    cpu = import_module("deity_informant_68000")
    layout = {"register_bytes": len(cpu.Registers().pack()), "fetch_bytes": cpu.FETCH_BYTES}
    options = {"address_bits": 24, "memory_bytes": RAM, **options}
    return Program(cpu.M68000, **layout, **options)


def _state(code, **registers):
    memory, data = bytearray(RAM), bytes.fromhex(code)
    memory[ENTRY : ENTRY + len(data)] = data
    return bytes(memory), import_module("deity_informant_68000").Registers(**registers).pack()


def _loop(passes):
    state = _state(CODE, d=(passes - 1, *[0] * 7))
    return (*state, ENTRY, STOP), {"limit": 99, "inputs": b"\xab\xcd" * passes}


def test_devices_above_the_ram():
    """Accesses past the RAM are ordered bytes on the port bus, at 24-bit addresses."""
    args, options = _loop(1)
    result = _program().run(*args, discover=True, **options)
    assert result.ports == (
        ("out", 0xFF8800, 7),
        ("out", 0xFF8801, 0),
        ("in", 0xFF8800, 0xAB),
        ("in", 0xFF8801, 0xCD),
    )
    assert result.memory[0x2000:0x2002] == b"\x12\x34" and len(result.memory) == RAM


@pytest.mark.skipif(not shutil.which("mlir-opt"), reason="needs LLVM 22's mlir-opt")
def test_compiled_big_endian_operand():
    """Two values of a patched operand make it a field, which then takes any value."""
    program = _program()
    args, options = _loop(2)
    program.run(*args, discover=True, **options)
    args, options = _loop(9)
    with pytest.raises(Unlifted):
        program.run(*args, **options)
    with compiled(program) as runner:
        result = runner.run(*args, **options)
    assert result == _program().run(*args, discover=True, **options)
    assert result.memory[0x2000:0x2002] == b"\x12\x3c"
    assert result.memory[PATCHED : PATCHED + 2] == b"\x12\x3d"


def test_execution_outside_the_ram():
    memory, registers = _state("4ef9 00fc0000")
    program = _program()
    program.discover(memory, [ENTRY])
    assert list(program.blocks) == [ENTRY]
    with pytest.raises(ValueError, match="outside the RAM at 0xfc0000"):
        program.run(memory, registers, ENTRY, STOP, limit=9, discover=True)
    with pytest.raises(Unlifted):
        program.run(memory, registers, ENTRY, STOP, limit=9)


def test_invalid_ram():
    with pytest.raises(ValueError, match="layout"):
        _program(memory_bytes=(1 << 24) + 1)
    with pytest.raises(ValueError, match="address width"):
        _program(address_bits=20)

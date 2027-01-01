"""Machine maps name a program's accesses without replacing their physical addresses."""

import shutil

import pytest
from retrochipmap import ValuePart, machine

from deity_informant.portable import Program
from deity_informant.portable_replay import compiled
from deity_informant.smc import exercise


def test_replay_machine():
    """The replay suite's C64 names firmware RAM and CPU vectors, and each chip a host adds."""
    target = exercise.C64.with_banks("SID", [0xD420, 0xD500, 0xDE00])
    for address, name in ((0x2B, "TXTTAB"), (0x0314, "CINV"), (0xFFFF, "CPU_IRQ_VECTOR_HI")):
        assert target.resolve("memory", address, "read").name == name
    assert target.spaces["memory"].volatile == ((0xD000, 0xE000),)
    for i, base in enumerate((0xD400, 0xD420, 0xD500, 0xDE00), 1):
        prefix = "SID" if i == 1 else f"SID{i}"
        reg = target.resolve("memory", base + 17, "write")
        assert reg.index == 2 and reg.part == ValuePart(f"{prefix}_V_PW", 12, 8, 15)
        reg = target.resolve("memory", base + 22, "write")
        assert reg.part == ValuePart(f"{prefix}_FC", 11, 3, 255)


@pytest.mark.parametrize("keyboard,colour", [(0xFF, 0), (0xFD, 2), (0xF8, 7)])
def test_spectrum_keyboard_border(keyboard, colour):
    """Read the CAPS SHIFT row and set the first attribute and border from the pressed keys."""
    z80 = pytest.importorskip("deity_informant_z80")
    corpus = pytest.importorskip("deity_informant_z80.corpus")
    pytest.importorskip("z80")
    reference = pytest.importorskip("deity_informant_z80.reference")
    profile = machine("spectrum48")
    # LD A,$FE / IN A,($FE) / CPL / AND 7 / LD ($5800),A / OUT ($FE),A
    code = bytes.fromhex("3e fe db fe 2f e6 07 32 00 58 d3 fe")
    entry = 0x8000
    stop = entry + len(code)
    image = bytearray(65536)
    image[entry:stop] = code
    case = corpus.Case(
        "keyboard-border",
        code,
        entry,
        stop,
        bytes(corpus.REGISTERS.size),
        bytes(image),
        entry,
        inputs=bytes([keyboard]),
        limit=6,
    )
    expected = reference.run(case)
    program = Program(z80.Z80, register_bytes=len(case.registers), fetch_bytes=4)
    program.discover(case.memory, [entry], stops=[stop])
    args = (case.memory, case.registers, entry, stop)
    events = []
    result = program.run(
        *args, inputs=case.inputs, limit=case.limit, observe=profile.observe(events.append)
    )
    assert result.registers == expected.registers and result.memory == expected.memory
    assert result.ports == expected.ports and result.memory[0x5800] == colour
    assert events == [
        ("port", 0xFEFE, "read", keyboard, "ULA_KEYBOARD_EAR", None),
        ("port", colour << 8 | 254, "write", colour, "ULA_BORDER_MIC_SPEAKER", None),
    ]
    assert profile.spaces["memory"].region(0x5800) == ("SCREEN_ATTRIBUTES", 0)
    assert profile.resolve("memory", 0xFEFE, "read") is None
    assert profile.resolve("port", 0xFEFF, "read") is None
    assert profile.resolve("port", 0x1234, "write").name == "ULA_BORDER_MIC_SPEAKER"
    if shutil.which("mlir-opt"):
        with compiled(program) as runner:
            assert runner.run(*args, inputs=case.inputs, limit=case.limit) == result

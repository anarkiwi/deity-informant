"""Machine descriptions identify accesses without replacing their physical addresses."""

import json
import shutil

import pytest

from deity_informant import profiles
from deity_informant.devices import ValuePart
from deity_informant.portable import Program
from deity_informant.portable_replay import compiled


def test_sid_banks():
    primary = profiles.builtin("c64")
    assert primary.resolve("memory", 1, "write").fixed
    assert not primary.resolve("memory", 3, "write").fixed
    multi = primary.with_banks("SID", [0xD420, 0xD500, 0xDE00])
    assert multi.spaces["memory"].volatile == ((0xD000, 0xE000),)
    assert primary.resolve("memory", 0xD427, "write").name == "SID_V_FREQ_LO"
    for i, base in enumerate((0xD400, 0xD420, 0xD500, 0xDE00), 1):
        prefix = "SID" if i == 1 else f"SID{i}"
        reg = multi.resolve("memory", base + 17, "write")
        packed = multi.resolve("memory", base + 23, "write")
        assert dict(packed.fields) == {f"{prefix}_RESONANCE": 240, f"{prefix}_FILTER_ROUTING": 15}
        assert reg.index == 2 and reg.name == f"{prefix}_V_PW_HI"
        assert reg.part == ValuePart(f"{prefix}_V_PW", 12, 8, 15)
        assert multi.resolve("memory", base + 22, "write").part == ValuePart(
            f"{prefix}_FC", 11, 3, 255
        )
    assert multi.resolve("memory", 0xD440, "read").addr == 0xD400
    with pytest.raises(ValueError, match="overlap"):
        primary.with_banks("SID", [0xDC00])


def test_custom_profile(tmp_path):
    spec = {
        "version": 1,
        "source": "test",
        "spaces": {"port": {"decode": [[255, 42, "STATUS", "CONTROL"]]}},
    }
    path = tmp_path / "user.json"
    path.write_text(json.dumps(spec))
    profile = profiles.load(path)
    assert profile.resolve("memory", 42, "read") is None
    assert profile.resolve("port", 0x12A, "read").name == "STATUS"
    assert profile.resolve("port", 0x12A, "write").name == "CONTROL"
    assert profile.resolve("port", 0x12B, "write") is None
    assert (42, 43) in profile.spaces["port"].volatile
    with pytest.raises(ValueError):
        profile.resolve("port", 65536, "read")


@pytest.mark.parametrize(
    "space",
    [
        {"registers": [[1, "A"], [1, "B"]]},
        {"groups": [[0, 1, 2, "row", ["A", "B"]]]},
        {"volatile": [[0, 4], [3, 6]]},
        {"mirrors": [[10, 11, 2]]},
        {"parts": [["A", "B", 9, 8, 255]]},
        {"parts": [["A", "B", 16, 8, 255]]},
        {"fixed": ["UNKNOWN"]},
        {"fields": [["A", "HIGH", 255]]},
        {"registers": [[1, "A"]], "fields": [["A", "HIGH", 240], ["A", "LOW", 31]]},
        {"registers": [[1, "A"]], "fields": [["A", "HIGH", 0]]},
        {"registers": [[1, "A"]], "fields": [["A", "HIGH", 240], ["A", "HIGH", 15]]},
        {"banks": {"A": [3, 4]}},
        {"decode": [[1, 2, "A", None]]},
        {"decode": [[1, 0, "A", None], [255, 254, "B", None]]},
        {"registers": [[1, "bad-name"]]},
        {"registers": [[1, "A"]], "latches": [["A", "B", ["C"]]]},
    ],
)
def test_invalid_profile(tmp_path, space):
    path = tmp_path / "map.json"
    path.write_text(json.dumps({"version": 1, "source": "test", "spaces": {"memory": space}}))
    with pytest.raises(ValueError):
        profiles.load(path)


@pytest.mark.parametrize("keyboard,colour", [(0xFF, 0), (0xFD, 2), (0xF8, 7)])
def test_spectrum_keyboard_border(keyboard, colour):
    """Read the CAPS SHIFT row and set the first attribute and border from the pressed keys."""
    z80 = pytest.importorskip("deity_informant_z80")
    corpus = pytest.importorskip("deity_informant_z80.corpus")
    pytest.importorskip("z80")
    reference = pytest.importorskip("deity_informant_z80.reference")
    profile = profiles.builtin("spectrum48")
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

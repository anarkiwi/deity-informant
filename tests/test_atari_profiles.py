"""Static console register identities on flat NMOS programs.

The 2600 uses 13 address pins and distinct TIA read and write selects. In native
7800 mode MARIA owns $20-$3f. INPTCTRL denotes the conventional setup write at
$01. The latch, cartridge banking, DMA, device timing and RAM aliasing are not
emulated. Storage labels cover the principal RAM windows and stack.

Atari's Stella Programmer's Guide and the MOS 6532 addressing table supplement
the memory maps cited by the profiles.
https://www.atariage.com/2600/programming/2600_101/docs/stella.html
https://retrosix.wiki/uploads/U9%20-%20RIOT%20%286532%29-1.pdf
"""

import shutil

import pytest
from deity_informant_6502.provider import Nmos

from deity_informant import call_layout
from deity_informant.portable import Program
from deity_informant.portable_replay import compiled
from deity_informant.profiles import builtin
from deity_informant.smc.asm import assemble


def _run(console, source, inputs):
    memory, labels = assemble(source, 0xF000)
    for addr, value in inputs.items():
        memory[addr] = value
    program = Program(
        Nmos,
        register_bytes=len(call_layout.INITIAL),
        fetch_bytes=call_layout.MAX_INSTRUCTION,
        scalar_temporaries=True,
    )
    events = []
    state = memory, call_layout.INITIAL, labels["entry"], labels["done"]
    result = program.run(
        *state, limit=16, discover=True, observe=builtin(console).observe(events.append)
    )
    if shutil.which("mlir-opt"):
        with compiled(program) as runner:
            assert runner.run(*state, limit=result.steps) == result
    assert all(e.space == "memory" and e.index is None for e in events)
    return result.memory, [(e.address, e.direction, e.name, e.value) for e in events]


def test_2600_tia_and_riot_aliases():
    memory, events = _run(
        "atari2600",
        """
entry:  LDA $e280
        STA $80
        STA $0296
        LDA $09
        EOR #$20
        STA $09
        STA $0142
done:   NOP
""",
        {0xE280: 0xEF, 0x09: 0x80},
    )
    assert memory[0x80] == 0xEF
    assert events == [
        (0xE280, "read", "SWCHA", 0xEF),
        (0x0296, "write", "TIM64T", 0xEF),
        (0x09, "read", "INPT1", 0x80),
        (0x09, "write", "COLUBK", 0xA0),
        (0x0142, "write", "WSYNC", 0xA0),
    ]


def test_7800_native_palette_and_display_list():
    memory, events = _run(
        "atari7800",
        """
entry:  LDA $0228
        STA $1800
        LDA #$18
        STA $2c
        LDA #$40
        STA $30
        STA $033f
        LDA $0382
        STA $19
done:   NOP
""",
        {0x0228: 0x80, 0x0382: 0x07},
    )
    assert memory[0x1800] == 0x80
    assert events == [
        (0x0228, "read", "MSTAT", 0x80),
        (0x2C, "write", "DPPH", 0x18),
        (0x30, "write", "DPPL", 0x40),
        (0x033F, "write", "P7C3", 0x40),
        (0x0382, "read", "SWCHB", 0x07),
        (0x19, "write", "AUDV0", 0x07),
    ]


@pytest.mark.parametrize("console", ["atari2600", "atari7800"])
def test_timer_selects_and_ram(console):
    profile = builtin(console)
    assert profile.resolve("memory", 0x03F6, "read").name == "INTIM"
    assert profile.resolve("memory", 0x03F6, "write").name == "TIM64T"
    assert profile.resolve("memory", 0x0285, "read").name == "INSTAT"
    assert profile.resolve("memory", 0x03BE, "write").name == "TIM64TI"
    assert profile.resolve("memory", 0x0080, "read") is None
    assert profile.resolve("memory", 0xF000, "write") is None


def test_console_specific_selects():
    vcs, pro = builtin("atari2600"), builtin("atari7800")
    assert vcs.resolve("memory", 0x24, "write").name == "HMBL"
    assert pro.resolve("memory", 0x24, "write").name == "WSYNC"
    assert vcs.resolve("memory", 0xE03C, "read").name == "INPT4"
    assert pro.resolve("memory", 0xE03C, "read") is None
    assert pro.resolve("memory", 0x3C, "write").name == "CTRL"
    assert pro.resolve("memory", 0x3C, "read") is None
    assert pro.resolve("memory", 0x28, "write") is None
    assert pro.resolve("memory", 0x01, "write").name == "INPTCTRL"
    assert vcs.spaces["memory"].region(0x01FF) == ("RIOT_RAM", 127)
    assert pro.spaces["memory"].region(0x27FF) == ("RAM", 4095)

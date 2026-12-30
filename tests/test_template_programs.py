"""Execution of certified synthetic play loops."""

import pytest

from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import Case


def _cursors(steps, origin):
    code = ["init: RTS", "play:"]
    data = ["table: .byte 2,11,5,23,17,9,4,31"]
    for voice, step in enumerate(steps):
        pos = f"pos{voice}"
        code.extend([f"LDX {pos}", "LDA table,X", f"STA ${0xD400 + 7 * voice:04X}", "TXA"])
        code.extend(["CLC", f"ADC #{step}", "AND #7"] if step is not None else ["EOR #3"])
        code.append(f"STA {pos}")
        data.append(f"{pos}: .byte {voice}")
    source = "\n".join([*code, "RTS", *data, "end:"])
    return Case("cursors", source, (), 16, origin)


_COUPLED = Case(
    "coupled",
    """init: RTS
play: LDA accum
CLC
ADC rate
STA accum
STA $D402
LDA rate
CLC
ADC accum
STA rate
STA $D409
INC independent
LDA independent
STA $D410
RTS
accum: .byte 1
rate: .byte 3
independent: .byte 0
end:
""",
    (),
    16,
)


@pytest.mark.parametrize("steps,origin", [((1, None, 3), 0x1000), ((None, 3, 1), 0x3800)])
def test_cursor_family(steps, origin):
    report = exercise(_cursors(steps, origin))
    assert report["io_addresses"] == [0xD400, 0xD407, 0xD40E]
    assert "read/ram/absx/multi-address" in report["signatures"]


def test_coupled_component():
    report = exercise(_COUPLED)
    assert report["io_addresses"] == [0xD402, 0xD409, 0xD410]
    assert report["metrics"]["memory_bytes"] == 3

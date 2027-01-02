"""Direct and indexed references to the same certified state bytes."""

import pytest

from deity_informant.smc.asm import assemble
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import Case

_SHARED = """init: RTS
play: INC state+2
LDA state+2
STA $D400
LDX #3
loop: LDA state,X
CLC
ADC state+1,X
STA state+1,X
DEX
BPL loop
LDA state+2
STA $D407
RTS
state: .byte 1,3,5,7,11
end:
"""


@pytest.mark.parametrize("origin", [0x1000, 0x3800])
def test_fixed_byte_in_overlapping_views(origin):
    _, labels = assemble(_SHARED, origin)
    report = exercise(Case("shared", _SHARED, (), 16, origin))
    state = labels["state"]
    groups = [(lo, hi) for lo, hi in report["memory"].values() if lo <= state + 2 <= hi]
    assert groups == [(state, state + 4)]
    assert report["io_addresses"] == [0xD400, 0xD407]


@pytest.mark.parametrize("indexed", [False, True])
def test_external_storage(indexed):
    """A second access by index keeps a byte in its table, from the base it indexes."""

    src = f"""
init:   LDA #5
        STA $20
        STA $0340
        RTS
play:   DEC $20
        BNE keep
        LDA #5
        STA $20
        INC $0340
keep:   LDA $0340
        STA $D400
        {"LDX $20" if indexed else ""}
        {"LDA $033f,X" if indexed else ""}
        {"STA $D402" if indexed else ""}
inn:    LDA #0
        STA $D401
        INC inn+1
        RTS
end:
"""
    report = exercise(Case("external", src, (), 16))
    groups = [(lo, hi) for lo, hi in report["memory"].values() if lo <= 0x340 <= hi]
    assert groups == [(0x33F, 0x344) if indexed else (0x340, 0x340)]
    assert report["metrics"]["smc_operands"] == 1

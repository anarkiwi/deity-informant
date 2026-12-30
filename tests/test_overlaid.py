"""Patched code the facts tell apart: a jump's operand its runs fetched, players of several start
states overlaid at one address."""

# pylint: disable=import-error,redefined-outer-name,unused-argument

import pytest

from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_certified import plays, translated

#: A jump through a table its operand picks by arithmetic on the song's data, and an immediate
#: operand play patches in the table's page.
JUMPED = """
tab:    .byte lo(j0),hi(j0),lo(j1),hi(j1)
rec:    .byte 0,1,1,0,1,0,0,1
        .byte 1,0,0,0,1,1,0,1
init:   AND #$01
        ASL A
        ASL A
        ASL A
        ADC #lo(rec)
        STA $FB
        LDA #hi(rec)
        STA $FC
        RTS
play:   LDY at
        INY
        TYA
        AND #$07
        STA at
        TAY
        LDA ($FB),Y
        ASL A
        ADC #lo(tab)
        STA go+1
go:     JMP (tab)
j0:     INC im+1
        JMP im
j1:     DEC im+1
        DEC im+1
im:     LDA #$10
        STA $C000
        RTS
at:     .byte 0
end:
"""


def overlaid(first, second, n=40):
    """Init copies the player ``first`` or, from the second start state, ``second`` over the
    ``n`` bytes ``ov`` play runs; each names its own bytes from ``ov``."""
    return f"""
init:   AND #$01
        BNE i1
        LDX #${n - 1:02X}
c0:     LDA p0,X
        STA ov,X
        DEX
        BPL c0
        RTS
i1:     LDX #${n - 1:02X}
c1:     LDA p1,X
        STA ov,X
        DEX
        BPL c1
        RTS
play:   JMP ov
p0:{first}
        .byte {",".join("0" * n)}
p1:{second}
        .byte {",".join("0" * n)}
ov:     .byte {",".join("0" * n)}
end:
"""


#: ``LDA #`` patched beside a counter in the player's own bytes.
COUNTS = """
        LDA #$10
        STA $C000
        INC ov+1
        RTS"""
#: Patches two operands past the first player's code.
PATCHES = """
        LDX ov+34
        INX
        STX ov+34
        TXA
        EOR #$55
        STA ov+21
        LDA ov+34
        STA ov+26
        CLC
        LDA #$00
        STA $C001
        LDA #$00
        STA $C002
        RTS
        .byte 0,0,0,3"""
#: An operand and state of its own where the other player executes code.
STATE = """
        LDX #$02
p1l:    LDA ov+24,X
        CLC
        ADC #$07
        STA ov+24,X
        STA $C002,X
        DEX
        BPL p1l
        INC ov+1
        DEC ov+1
        RTS
        .byte 0,1,2,3"""


@pytest.mark.parametrize(
    "src, cells",
    [
        (JUMPED, lambda at: {at["im"] + 1}),
        (overlaid(COUNTS, PATCHES), lambda at: {at["ov"] + d for d in (1, 21, 26)}),
        (overlaid(PATCHES, COUNTS), lambda at: {at["ov"] + d for d in (1, 21, 26)}),
        (overlaid(PATCHES, STATE), lambda at: {at["ov"] + 21}),
        (overlaid(STATE, PATCHES), lambda at: {at["ov"] + 21}),
        (overlaid(COUNTS, STATE), lambda at: {at["ov"] + 1}),
    ],
    ids=[
        "jump",
        "counts-patches",
        "patches-counts",
        "patches-state",
        "state-patches",
        "counts-state",
    ],
)
def test_patched_instruction_bytes_have_storage(prefix, tmp_path, src, cells):
    """What the runs fetched decides the code: a computed jump's pointers and, where the start
    states hold unlike players at one address, each player's instructions."""
    labels, img, *out = translated(prefix, src, {})
    c, _, info = out[0]
    for address in cells(labels):
        assert any(lo <= address <= hi for lo, hi in info["memory"].values())
    plays(tmp_path, img, labels, c, info, 40)

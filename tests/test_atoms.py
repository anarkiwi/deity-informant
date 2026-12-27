"""How the C spells what a player's loops are made of: tests of a bit, counters, rows, positions
in programs, offsets from a pointer and the registers of a voice.

Each program here is a small player of its own, lifted with its run facts and replayed against
the reference interpreter.
"""

import re

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_certified import proof, started
from deity_informant import cgen

pytestmark = T.pytestmark


def tune(prefix, tmp_path, src, calls=60, accs=(0,), **kw):
    """``(play's C, .h, info)`` of ``src``, lifted with the facts of what ``init`` leaves for each
    of ``accs`` and replayed from each."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, ("init", "play"), list(accs))
    facts = proof(img, labels, ("init", "play"), accs=list(accs))
    kw |= {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix}
    c, h, info = cgen.translate(img, ents, [T.W.IO], (), proof=facts, header="t.h", **kw)
    for a in accs:
        run = [("init", a)] + [("play", 0)] * calls
        T.play(tmp_path / str(a), c, info["headers"], img, labels, run)
    return c[c.index("CGEN_STORAGE") :], h, info


#: A pointer kept from call to call, stepped past each byte it gives, a counter at $01 beside it.
NEXT_BYTE = """
init:   LDA tabs
        STA $FB
        LDA tabs+1
        STA $FC
        LDA #$00
        STA $01
        RTS
play:   LDY #$01
        LDA ($FB),Y
        STA $C000
        INC $FB
        INC $01
        LDX $01
        CPX #$03
        BNE done
        LDA tabs
        STA $FB
        LDX #$00
        STX $01
done:   LDA $01
        STA $C001
        RTS
tabs:   .byte lo(p0),hi(p0)
        .byte 0,0,0,0
p0:     .byte 7,1,2,3,4
end:
"""


def test_a_displacement_of_a_pointer_is_a_number(prefix, tmp_path):
    """The byte after the one a pointer is at is at ``1 +`` it, whatever is kept at address 1."""
    c, h, _ = tune(prefix, tmp_path, NEXT_BYTE)
    assert re.search(r"R0_ORG 0x0001", h) and "data_at(O0_0, 1 + word_at(R1, 0))" in c


#: A program's byte tested by shifts, $40 a rest and $20 a tie, where another's sign lets it.
SHIFTED = """
init:   LDA #$00
        STA pos
        RTS
play:   LDX pos
        INX
        CPX #$05
        BNE keep
        LDX #$00
keep:   STX pos
        LDA stop,X
        BMI out
        LDA prog,X
        STA ctl
        ASL A
        BMI rest
        LDA ctl
        ASL A
        ASL A
        BMI tie
        LDA #$11
        STA $C000
        RTS
rest:   LDA #$10
        STA $C001
        RTS
tie:    LDA ctl
        STA $C002
out:    RTS
pos:    .byte 0
ctl:    .byte 0
prog:   .byte $01,$40,$20,$A0,$21
stop:   .byte 5,7,9,$80,0
end:
"""


def test_a_test_of_one_bit_masks_it(prefix, tmp_path):
    """Whichever shift and flag the code tests a bit by, the C masks that bit of the byte; the
    sign of a byte itself is its sign, compared with 0."""
    c, _, _ = tune(prefix, tmp_path, SHIFTED)
    assert re.search(r"\(v\d+ & 0x40\) [!=]= 0", c) and re.search(r"\(v\d+ & 0x20\) [!=]= 0", c)
    assert re.search(r"\(int8_t\)\w+\[v\d+\] (<|>=) 0\b", c)
    assert "<<" not in c

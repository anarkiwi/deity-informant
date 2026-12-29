"""State summaries of programs with conditional updates."""

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_playloop import CURSOR, SWEEP, moves

pytestmark = T.pytestmark

#: A tempo stepped, then tested, that starts again as a byte play leaves alone; a level moved the
#: way a sign says; bytes counted down to zero and left there by a loop, each of which that comes
#: to zero counts another up.
GATED = """
entry:  DEC tick
        BPL out
        LDA speed
        STA tick
        LDA way
        BMI down
        INC level
        BNE turn
down:   DEC level
turn:   LDA level
        AND #$03
        BNE out
        LDA way
        EOR #$80
        STA way
out:    LDX #$02
each:   LDA left,X
        BEQ skip
        DEC left,X
        BNE skip
        INC over
skip:   DEX
        BPL each
        LDA level
        STA $C000
        LDA over
        STA $C001
        RTS
tick:   .byte 2
speed:  .byte 1
way:    .byte 0
level:  .byte 1
over:   .byte 0
left:   .byte 9,4,200
end:
"""
#: A byte searched for by a loop whose turns no constant bounds, by a mark that ends the list, and
#: kept; the last one found is told by another that a list ended.
SEARCH = """
entry:  LDY from
look:   LDA list,Y
        BEQ none
        INY
        CMP want
        BNE look
        STY from
        STA held
        INC want
        LDA want
        AND #$03
        STA want
        JMP out
none:   LDY #$00
        STY from
        LDA ended
        EOR #$01
        STA ended
out:    LDA held
        STA $C000
        LDA ended
        STA $C001
        RTS
from:   .byte 0
want:   .byte 1
held:   .byte 0
ended:  .byte 0
list:   .byte 3,1,2,5,3,1,1,2,9,3,0
end:
"""
#: A count compared with a tempo another byte holds, which changes when a third says so.
VERSUS = """
entry:  INC count
        LDA count
        CMP tempo
        BCC out
        LDA #$00
        STA count
        INC row
        LDA row
        AND #$07
        BNE out
        LDA tempo
        EOR #$05
        STA tempo
out:    LDA count
        STA $C000
        LDA row
        STA $C001
        RTS
count:  .byte 0
row:    .byte 0
tempo:  .byte 3
end:
"""

#: A count kept within a limit another byte holds, both of which a way in may have started again.
LIMIT = """
entry:  DEC tick
        BPL in
        LDA #$03
        STA tick
        LDX from
        LDA counts,X
        STA count
        LDA limits,X
        STA limit
        INX
        TXA
        AND #$03
        STA from
in:     LDA count
        CLC
        ADC #$03
        CMP limit
        BCC keep
        LDA limit
keep:   STA count
        STA $C000
        RTS
tick:   .byte 0
from:   .byte 0
count:  .byte 0
limit:  .byte 9
counts: .byte 1,7,4,20
limits: .byte 9,30,5,22
end:
"""
#: Commands read until a note is: what one turn of the loop sets is there whatever the last one
#: found.
TURNS = """
entry:  LDX pos
next:   LDA song,X
        INX
        CMP #$04
        BCC rest
        CMP #$40
        BCC note
        CMP #$C0
        BCS over
        STA mode
        STA $C002
over:   STA $C001
        JMP next
note:   STA $C000
        INC mode
rest:   TXA
        AND #$07
        STA pos
        RTS
pos:    .byte 0
mode:   .byte 0
song:   .byte $81,$01,$C0,$90,$02,$03,$C1,$05,$04,$82,$07
end:
"""
#: A byte read at a position two flags each add one to, a pointer loaded from halves and moved on,
#: and a byte of an array read after the array is stored to.
VALUES = """
entry:  LDY #$00
        LDA ($FB),Y
        STA $C002
        LDA kept
        STA $C003
        LDA last
        STA $C004
        INC count
        LDA count
        AND #$03
        TAY
        LDX base
        LSR
        BCC one
        STA $C000
        INX
one:    LDA count
        AND #$04
        BEQ two
        STA $C001
        INX
two:    LDA data,X
        STA kept
        LDA lows,Y
        CLC
        ADC #$05
        STA $FB
        LDA highs,Y
        ADC #$00
        STA $FC
        LDA kept
        STA made,Y
        LDA made+2
        STA last
        RTS
count:  .byte 0
base:   .byte 1
kept:   .byte 0
last:   .byte 0
data:   .byte 9,8,7,6
lows:   .byte $F0,$FE,$10,$20
highs:  .byte $20,$20,$21,$21
made:   .byte 1,2,3,4
end:
"""
#: A byte of the state stored to by its address and read at an index, and one no store reaches.
FLAGS = """
entry:  LDA seen
        STA $C002
        LDA other
        STA $C003
        INC count
        LDA count
        AND #$01
        STA flags
        LDY voice
        LDA flags,Y
        STA seen
        STA $C000
        LDA rest,Y
        STA other
        STA $C001
        INY
        CPY #$03
        BCC on
        LDY #$00
on:     STY voice
        RTS
count:  .byte 0
voice:  .byte 0
seen:   .byte 0
other:  .byte 0
flags:  .byte 0,5,6
rest:   .byte 7,8,9
end:
"""
PROGRAMS = {
    "flags": FLAGS,
    "values": VALUES,
    "turns": TURNS,
    "limit": LIMIT,
    "gated": GATED,
    "sweep": SWEEP,
    "cursor": CURSOR,
    "search": SEARCH,
    "versus": VERSUS,
}


@pytest.mark.parametrize("src", PROGRAMS.values(), ids=PROGRAMS)
def test_conditional_state_summaries(prefix, tmp_path, src):
    """Replay the generated C and keep only aggregate facts per byte."""
    _, got = moves(prefix, tmp_path, src, gotos=None)
    assert "loops" not in got
    rows = [r for group in ("cells", "elements", "words") for r in got[group].values()]
    assert rows and all("role" in r and "moves" not in r for r in rows)


def test_saturating_counter(prefix, tmp_path):
    labels, got = moves(prefix, tmp_path, GATED, gotos=None)
    for a in range(labels["left"], labels["left"] + 3):
        row = got["cells"][a]
        assert row["role"] == "counter" and row["steps"] == [-1] and row["sets"] == [0]

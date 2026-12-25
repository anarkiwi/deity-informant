"""Operations the lift fuses in a routine inlined into its caller, and the run facts."""

import test_certified as C
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

pytestmark = C.T.pytestmark

#: A routine play calls once reads a row pointer from a table and a byte through it; each
#: state's rows are its own, the second state's past the first's.
ROWS = """
init:   AND #1
        TAX
        LDA start,X
        STA row
        LDA #0
        STA step
        RTS
play:   JSR next
        STA $C000
        RTS
next:   LDA row
        CLC
        ADC step
        ASL A
        TAX
        LDA ptrs,X
        STA $FB
        LDA ptrs+1,X
        STA $FC
        LDA step
        EOR #1
        STA step
        TAY
        LDA ($FB),Y
        RTS
row:    .byte 0
step:   .byte 0
start:  .byte 0,2
        .org $1100
ptrs:   .byte lo(r0),hi(r0),lo(r1),hi(r1),lo(r2),hi(r2),lo(r3),hi(r3)
        .org $1200
r0:     .byte 1,2
r1:     .byte 3,4
r2:     .byte 5,6
r3:     .byte 7,8
end:
"""


def test_an_inlined_fused_load_is_no_instructions(prefix, tmp_path):
    """The pointer word the lift loads in one operation, inlined through the call, is of no
    instruction, so each state's header keeps the table it reads. Both states replay."""
    labels, img, c, info = C.objects_of(ROWS, prefix)
    C.plays(tmp_path, img, labels, c, info, 4)

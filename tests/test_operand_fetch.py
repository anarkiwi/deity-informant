"""Loads of an instruction's data address (a patched operand's bytes) beside its data's."""

import test_cgen as T
from test_certified import plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

pytestmark = T.pytestmark

#: A load at a patched base: play steps the low byte of its operand through four rows, whose
#: bytes, the load's values, are all above the operand's first values.
STEPPED = """
init:   LDA #0
        STA rd+1
        RTS
play:   LDY #0
rd:     LDX rows,Y
        STX $C000
        LDA rd+1
        CMP #9
        BNE next
        LDA #$FD
next:   CLC
        ADC #3
        STA rd+1
        RTS
        .org $1100
rows:   .byte 9,10,11,12,13,14,15,16,17,18,19,20
end:
"""


def test_a_patched_operands_values_are_not_its_loads(prefix, tmp_path):
    """A load at a patched base reads every row the operand steps through: the operand byte
    the instruction fetches does not take the loaded register's values. Both states replay."""
    labels, img, *out = translated(prefix, STEPPED, {})
    c, _, info = out[0]
    rows = labels["rows"]
    assert {rows + 3 * k for k in range(4)} <= {
        a for lo, hi in info["song_data"] for a in range(lo, hi + 1)
    }
    held = {a for org, n in info["regions"] for a in range(org, org + n)}
    assert {rows + 3 * k for k in range(4)} <= held
    plays(tmp_path, img, labels, c, info, 6)

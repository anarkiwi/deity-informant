"""How the C prints a position in data a routine steps and reads through."""

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

pytestmark = T.pytestmark

#: Records of a byte and, by two of its bits, one or two more, read at a position each step
#: of which reads the next byte.
RECORDS = """
entry:  LDY pos
        LDA song,Y
        STA $C000
        AND #$20
        BEQ short
        {step}
        LDA song,Y
        STA $C001
short:  LDA song,Y
        STA $C002
        AND #$40
        BEQ done
        {step}
        LDA song,Y
        STA $C003
done:   INY
        LDA song,Y
        BNE keep
        LDY #$00
keep:   STY pos
        RTS
pos:    .byte 0
song:   .byte 1,33,3,4,64,99,38,7,96,97,64,5,0,0,0,0
end:
"""


@pytest.mark.parametrize("step", ["INY", "INY\n        INY"])
def test_stepped_reads(prefix, tmp_path, step):
    """Replay each variable length record over successive calls."""
    T.check(prefix, tmp_path, RECORDS.format(step=step), T.entry_calls([0], 12))

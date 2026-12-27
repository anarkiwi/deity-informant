"""How the C prints a position in data a routine steps and reads through."""

import re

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


@pytest.mark.parametrize("step, by", [("INY", 1), ("INY\n        INY", 2)])
def test_a_position_stepped_and_passed_on_is_read_through_once_stepped(prefix, tmp_path, step, by):
    """The step is one assignment to the position, and the read after it adds nothing."""
    c, _, _ = T.check(prefix, tmp_path, RECORDS.format(step=step), T.entry_calls([0], 12))
    arm = re.search(r"& 0x40\) != 0\) \{(.*?)\n  \}", c, re.S)[1]
    at = re.search(rf"\b(v\d+) = \1 \+ {by};", arm)
    assert at, arm
    assert re.search(rf"io_write\(0xC003, [^;]*\b{at[1]}\b[^;+]*\);", arm[at.end() :]), arm
    assert arm.count("+") == 1, arm

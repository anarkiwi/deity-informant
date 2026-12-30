"""A signed byte added to a split word, whose high byte a branch on its sign steps, as one sum."""

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

pytestmark = T.pytestmark

SLIDE = """
entry:  AND #$07
        TAX
        LDY slot
        LDA delta,X
        {sign} plus
        {step}
plus:   {between}CLC
        ADC lo,Y
        STA lo,Y
        BCC done
        LDA hi,Y
        ADC #$00
        STA hi,Y
done:   LDA lo,Y
        STA $C000
        LDA hi,Y
        STA $C001
        RTS
delta:  .byte $00,$01,$7F,$80,$81,$FF,$FE,$40
slot:   .byte 0
pad:    .byte 0
lo:     .byte $10
hi:     .byte $20
end:
"""
DOWN = "PHA\n LDA hi,Y\n SEC\n SBC #$01\n STA hi,Y\n PLA\n"


def slide(prefix, tmp_path, sign="BPL", step=DOWN, between=""):
    """The C of ``entry`` of :data:`SLIDE`, replayed over every delta, and its info."""
    src = SLIDE.format(sign=sign, step=step, between=between)
    T.check(prefix, tmp_path, src, T.entry_calls(range(8), 60))


def test_a_signed_byte_is_added_to_its_word(prefix, tmp_path):
    """Compare the sign extension with the interpreter across every delta."""
    slide(prefix, tmp_path)


@pytest.mark.parametrize(
    "change",
    [
        {"sign": "BMI"},
        {"step": DOWN.replace("SBC #$01", "SBC #$02")},
        {"step": DOWN.replace("STA hi,Y", "STA pad")},
        {"between": "LDX hi\n        STX $C002\n        "},
    ],
    ids=["other sign", "other step", "other byte", "read between"],
)
def test_other_steps_stay_branches(prefix, tmp_path, change):
    """A step on the other sign, by another amount, of another byte, or whose byte is read
    before the sum is no sign extension."""
    slide(prefix, tmp_path, **change)

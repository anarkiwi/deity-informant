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
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8), 60))
    return T.body_of(c, "entry"), info


def test_a_signed_byte_is_added_to_its_word(prefix, tmp_path):
    """The high byte stepped down where the byte is negative, then the carry of the low sum,
    is the word plus the byte sign-extended: no branch is left."""
    body, info = slide(prefix, tmp_path)
    assert "(int8_t)" in body and "if (" not in body, body
    assert info["idioms"]["add"] == 1
    assert len(info["provenance"]["signed_words"]) == 1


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
    body, info = slide(prefix, tmp_path, **change)
    assert "+ (int8_t)" not in body and not info["provenance"]["signed_words"], body

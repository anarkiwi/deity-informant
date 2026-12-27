"""Lift and replay word sums spelled every way independent choices give, each read as one sum."""

import itertools
import re

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import reader

pytestmark = T.pytestmark

#: A loop over eight records running ``{}``, then writing the word it leaves.
FRAME = """
entry:  LDX #$07
loop:   {}
        LDA lo,X
        STA $C000,X
        LDA hi,X
        STA $C008,X
        LDA top,X
        STA $C010,X
        DEX
        BMI fin
        JMP loop
fin:    RTS
lo:     .byte 0,1,127,128,254,255,3,200
hi:     .byte 0,255,127,128,1,254,9,64
top:    .byte 0,0,255,1,2,3,4,5
q:      .byte 1,255,128,127,0,3,254,77
d:      .byte 5,250,7,1,255,128,2,90
e:      .byte 0,1,2,255,128,0,127,3
n:      .byte 3,2,1,0,255,254,8,7
end:
"""
GAPS = {
    "none": "",
    "store": "LDY #$01\nLDA #$07\nSTA top,Y",
    "branch": "LDY e,X\nBMI over\nINC top,X\nover:",
}
OPERANDS = {
    "word": ("d,X", "e,X"),
    "constant": ("#$05", "#$00"),
    "same": ("q,X", "q,X"),
    "complement": ("d,X", "e,X"),
}


def spellings():
    """``(kind, code)`` of a word plus or minus an operand: every choice of the operand, the
    carry in, how the high byte steps, which half is stored first and what runs between."""
    for op, operand, bit, order, gap in itertools.product(
        ("ADC", "SBC"), OPERANDS, (False, True), ("low", "high", "branch"), GAPS
    ):
        if gap != "none" and order != "low" or order == "branch" and operand != "constant":
            continue
        if operand == "complement" and op == "SBC":
            continue
        carry = "LDA n,X\nLSR A" if bit else ("CLC" if op == "ADC" else "SEC")
        low, high = OPERANDS[operand]
        if operand == "complement":
            low = f"{carry}\nLDA {low}\nEOR #$FF\nADC lo,X"
            high = f"LDA {high}\nEOR #$FF\nADC hi,X"
        else:
            low, high = f"{carry}\nLDA lo,X\n{op} {low}", f"LDA hi,X\n{op} {high}"
        skip, step = ("BCC", "INC") if op == "ADC" else ("BCS", "DEC")
        code = {
            "low": f"{low}\nSTA lo,X\n{GAPS[gap]}\n{high}\nSTA hi,X",
            "high": f"{low}\nPHA\n{high}\nSTA hi,X\nPLA\nSTA lo,X",
            "branch": f"{low}\nSTA lo,X\n{skip} same\n{step} hi,X\nsame:",
        }[order]
        name = "-".join((op, operand, "bit" if bit else "clear", order, gap))
        yield pytest.param(code, id=name)


def lifted(prefix, tmp_path, code):
    """``(body, idioms)`` of :data:`FRAME` running ``code``, replayed exactly."""
    code = "\n".join(x if ":" in x else f"        {x}" for x in code.splitlines() if x)
    c, _, info = T.check(prefix, tmp_path, FRAME.format(code.strip()), T.entry_calls([0], 40))
    return T.body_of(reader.Lift(c, info).bytewise, "entry"), info["idioms"]


def joined(body):
    """The number of bytes ``body`` adds or subtracts a carry to that a compare makes."""
    return len(re.findall(r"[+-] \(\w+ (?:<|>|<=|>=) \w+\)|\bc\d+;", body))


@pytest.mark.parametrize("code", spellings())
def test_a_word_sum_is_one_operation(prefix, tmp_path, code):
    """However its halves are spelled, a word sum is one operation and leaves no carry."""
    body, idioms = lifted(prefix, tmp_path, code)
    assert idioms["add"] + idioms["sub"] == 1 and not joined(body), body


@pytest.mark.parametrize(
    "code, shape",
    [
        (
            "LDA lo,X\nEOR #$FF\nCLC\nADC #$01\nSTA lo,X\nLDA hi,X\nEOR #$FF\nADC #$00\nSTA hi,X",
            "0 - ",
        ),
        (
            "LDA lo,X\nCMP d,X\nLDA hi,X\nSBC #$00\nSTA hi,X\nLDA lo,X\nSEC\nSBC d,X\nSTA lo,X",
            " - ",
        ),
        (
            "LDA d,X\nBPL up\nDEC hi,X\nup: CLC\nADC lo,X\nSTA lo,X\nBCC same\nINC hi,X\nsame:",
            "(int8_t)",
        ),
    ],
    ids=["negated", "borrow-by-compare", "signed"],
)
def test_other_word_sums(prefix, tmp_path, code, shape):
    """A word negated, one whose borrow a compare makes, and one a signed byte is added to."""
    body, idioms = lifted(prefix, tmp_path, code)
    assert idioms["add"] + idioms["sub"] == 1 and shape in body and not joined(body), body
    assert "if (" not in body.replace("if (v1 == 0)", ""), body


def test_a_byte_taking_its_own_carry_is_no_word(prefix, tmp_path):
    """A sum whose carry is added back to it is a byte: no word has it for both halves."""
    code = "CLC\nLDA q,X\nADC d,X\nSTA lo,X\nADC #$00\nSTA hi,X"
    _, idioms = lifted(prefix, tmp_path, code)
    assert not idioms["add"] and not idioms["sub"]


def test_operands_pair_in_the_order_both_halves_add_them(prefix, tmp_path):
    """Two table words added pair each high byte with the low byte in its place."""
    code = "CLC\nLDA lo,X\nADC d,X\nSTA lo,X\nLDA hi,X\nADC e,X\nSTA hi,X"
    body, _ = lifted(prefix, tmp_path, code)
    words = re.findall(r"\(\(uint16_t\)(\w+)\[[^]]*\] << 8\) \| (\w+)\[", body)
    assert len(words) == 2 and words[0][0][0] == words[0][1][0], body


@pytest.mark.parametrize("stray", ["", "        STA hi,Y\n"])
def test_a_high_byte_kept_in_memory_across_a_loop(prefix, tmp_path, stray):
    """The high byte a loop steps in memory on a carry is a word with the low byte in a
    register, whether or not another store in the loop may write it."""
    src = f"""
entry:  TAY
        LDX #7
        LDA #0
        STA hi
loop:   CLC
        ADC deltas,X
        BCC skip
        INC hi
skip:
{stray}        DEX
        BPL loop
        STA $C000
        LDA hi
        STA $C001
        RTS
deltas: .byte 200,100,250,3,90,255,128,77
hi:     .byte 0,0
end:
"""
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls([0, 1], 2))
    assert info["idioms"]["add"] == 1, T.body_of(c, "entry")
    assert "+ 1" not in T.body_of(c, "entry") and "R0[0]" in T.body_of(c, "entry"), c


def test_a_word_halved_then_added_is_one_word(prefix, tmp_path):
    """The two bytes a loop halves and then adds are the halves of one word, not joined again."""
    src = """
entry:  AND #$03
        TAX
        STX $02
        LDA #0
        STA $03
loop:   LDA $03
        LSR A
        STA $03
        LDA $02
        ROR A
        STA $02
        DEX
        BPL loop
        CLC
        ADC lo
        STA $C000
        LDA $03
        ADC hi
        STA $C001
        RTS
lo:     .byte 200
hi:     .byte 3
end:
"""
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(range(4), 2))
    assert "<< 8" not in T.body_of(c, "entry"), c

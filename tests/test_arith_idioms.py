"""Lift and replay multi-byte arithmetic spelled byte by byte, each read as one operation."""

import re

import pytest
from wayward_eagle.c import query

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_split_arithmetic import _binary

pytestmark = T.pytestmark

DELTAS = "dlo: .byte 1,2,3,4,250,251,252,253\nlo: .byte 0\nhi: .byte 0\nend:\n"
OUT = "skip:   LDA lo\n        STA $C000\n        LDA hi\n        STA $C001\n        RTS\n"
WORDS = """
alo: .byte $00,$FF,$00,$FF,$80,$00,$01,$FF
ahi: .byte $00,$FF,$01,$00,$7F,$80,$00,$FF
blo: .byte $00,$01,$01,$FF,$80,$01,$FF,$FF
bhi: .byte $00,$00,$00,$00,$80,$80,$FF,$FF
end:
"""
STEP = """
entry:  AND #$07
        TAX
        {setup}
        LDA lo
        {op} dlo,X
        STA lo
        {branch} skip
        {step} hi
"""
COUNTER = {
    "inc": "entry:  INC lo\n        BNE skip\n        INC hi\n",
    "dec": "entry:  LDA lo\n        BNE down\n        DEC hi\ndown:   DEC lo\n",
}
SHIFT = {
    "shl": "LDA alo,X\n ASL A\n STA $C000\n LDA ahi,X\n ROL A\n",
    "shr": "LDA ahi,X\n LSR A\n STA $C000\n LDA alo,X\n ROR A\n",
}
MEMORY = {
    "shl": "entry:  STA lo\n        ASL lo\n        ROL hi\n",
    "shr": "entry:  STA hi\n        LSR hi\n        ROR lo\n",
}
REGISTER = """
entry:  AND #$07
        TAX
        LDY hi
        LDA lo
        {setup}
        {op} dlo,X
        {branch} skip
        {step}
skip:   STA lo
        STA $C000
        STY hi
        STY $C001
        RTS
"""
REPEATED = {
    "shl": "entry:  ASL A\n ROL hi\n ASL A\n ROL hi\n ASL A\n ROL hi\n STA lo\n",
    "shr": "entry:  LSR hi\n ROR A\n LSR hi\n ROR A\n LSR hi\n ROR A\n STA lo\n",
}


def idioms(info, **want):
    """Whether ``info`` counts the idioms ``want`` and no others."""
    return info["idioms"] == {k: want.get(k, 0) for k in ("add", "sub", "shl", "shr", "store")}


def shifts(c, op):
    """The constants the ``op`` shifts of ``c`` shift by."""
    return sorted(int(n.right.value, 0) for n in _binary(c) if n.op == op)


@pytest.mark.parametrize("source,high", [(STEP + OUT, "{} hi"), (REGISTER, "{}")])
@pytest.mark.parametrize(
    "kind,setup,op,branch,step",
    [("add", "CLC", "ADC", "BCC", "IN"), ("sub", "SEC", "SBC", "BCS", "DE")],
)
def test_carry_branch_steps_high_byte(
    prefix, tmp_path, source, high, kind, setup, op, branch, step
):
    """A carry branch around the step of the high byte, in memory or a register, is the
    word operation's high byte."""
    step = high.format(step + ("C" if "hi" in high else "Y"))
    src = source.replace("{step} hi", "{step}").format(setup=setup, op=op, branch=branch, step=step)
    c, _, info = T.check(prefix, tmp_path, src + DELTAS, T.entry_calls(range(8), 40))
    assert idioms(info, **{kind: 1}), info["idioms"]
    assert "if (" not in T.body_of(c, "entry") and shifts(c, ">>") == [8], c


@pytest.mark.parametrize("kind,way", [("add", "inc"), ("sub", "dec")])
def test_word_counter(prefix, tmp_path, kind, way):
    """A byte stepped past its wrap with the byte above stepped on the wrap is a word step."""
    src = COUNTER[way] + OUT + "lo: .byte 0\nhi: .byte 0\nend:\n"
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls([0], 600))
    assert idioms(info, **{kind: 1}), info["idioms"]
    assert "if (" not in T.body_of(c, "entry"), c


def test_word_step_a_compare_skips_is_one_sum(prefix, tmp_path):
    """A word step in registers a compare skips: the low byte the wrap leaves zero is the
    sum's, so no choice tests it for the value it holds."""
    src = """
entry:  AND #$07
        TAX
        LDY ahi,X
        LDA alo,X
        CPX #$02
        BCC skip
        CLC
        ADC #$01
        BNE skip
        INY
skip:   STA $C000
        STY $C001
        RTS
"""
    c, _, info = T.check(prefix, tmp_path, src + WORDS, T.entry_calls(range(8), 2))
    assert "?" not in T.body_of(c, "entry") and idioms(info, add=1), c


def test_step_join_takes_each_side(prefix, tmp_path):
    """A stepped high byte whose flags the join tests keeps both sides' values."""
    src = STEP.format(setup="CLC", op="ADC", branch="BCC", step="INC")
    src += "skip:   BNE done\n        STX $C002\ndone:   LDA hi\n        STA $C001\n        RTS\n"
    _, _, info = T.check(prefix, tmp_path, src + DELTAS, T.entry_calls(range(8), 80))
    assert idioms(info, add=1), info["idioms"]


@pytest.mark.parametrize("kind", ["shl", "shr"])
def test_register_shift(prefix, tmp_path, kind):
    """A byte shift and the rotate taking its carry are one word shift."""
    src = "entry:  AND #$07\n TAX\n " + SHIFT[kind] + " STA $C001\n RTS\n"
    c, _, info = T.check(prefix, tmp_path, src + WORDS, T.entry_calls(range(8)))
    assert idioms(info, **{kind: 1}), info["idioms"]
    assert shifts(c, "<<" if kind == "shl" else ">>").count(1) == 1, c
    assert 7 not in shifts(c, "<<") + shifts(c, ">>"), c


@pytest.mark.parametrize("source,count", [(MEMORY, 1), (REPEATED, 3)])
@pytest.mark.parametrize("kind", ["shl", "shr"])
def test_memory_shift(prefix, tmp_path, kind, source, count):
    """A word shifted in memory, a bit at a time, is shifted once by the count and stored a
    byte at a time."""
    src = source[kind] + OUT + "lo: .byte 0\nhi: .byte 0\nend:\n"
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(0, 256, 5), 3))
    assert info["idioms"][kind] == 1, info["idioms"]
    assert shifts(c, "<<" if kind == "shl" else ">>").count(count) == 1, c
    assert not (set(range(1, 8)) - {count}) & set(shifts(c, "<<") + shifts(c, ">>")), c


@pytest.mark.parametrize("index", ["", ",X"])
def test_double_increment_is_one_store(prefix, tmp_path, index):
    """A store the next store to its byte overwrites is dropped."""
    src = f"""
entry:  AND #$03
        TAX
        INC cnt{index}
        INC cnt{index}
        LDA cnt{index}
        STA $C000
        RTS
cnt:    .byte 0,0,0,0
end:
"""
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(4), 70))
    body = T.body_of(c, "entry")
    assert idioms(info) and len(re.findall(r"R0\[\w+\] \+= 2;", body)) == 1, c
    assert body.count("R0[") == 1, c


def test_read_between_stores_keeps_both(prefix, tmp_path):
    """A store a read between it and the next store to its byte may reach stays."""
    src = """
entry:  TAX
        INC cnt
        LDA cnt,X
        STA $C000
        INC cnt
        RTS
cnt:    .byte 0,7
end:
"""
    _, _, info = T.check(prefix, tmp_path, src, T.entry_calls([0, 1], 150))
    assert idioms(info), info["idioms"]


def test_word_and_its_test_count_once(prefix, tmp_path):
    """A subtraction and the branch on its borrow read one word, compared as words."""
    src = """
entry:  AND #$07
        TAX
        SEC
        LDA alo,X
        SBC blo,X
        STA $C000
        TAY
        LDA ahi,X
        SBC bhi,X
        STA $C001
        BCS clear
        STY $C002
clear:  RTS
"""
    c, _, info = T.check(prefix, tmp_path, src + WORDS, T.entry_calls(range(8)))
    assert idioms(info, sub=1), info["idioms"]
    binary = _binary(c)
    assert sum(n.op == "-" for n in binary) == 1, c
    assert sum(n.op in {"<", "<=", ">", ">="} for n in binary) == 1, c


def test_carry_of_a_sum_is_no_borrow(prefix, tmp_path):
    """A sum's carry subtracted from unrelated bytes does not pair them into words."""
    table = ",".join(str(x * 7 & 255) for x in range(256))
    src = f"""
entry:  AND #$07
        TAX
        CLC
        LDA alo,X
        ADC blo,X
        TAY
        LDA tab+1,Y
        SBC tab,Y
        STA $C001
        RTS
tab:    .byte {table},0
"""
    c, _, info = T.check(prefix, tmp_path, src + WORDS, T.entry_calls(range(8)))
    assert info["idioms"]["sub"] == 0, info["idioms"]
    assert 8 not in shifts(c, "<<"), c


def test_compact_keeps_the_step_a_branch(prefix, tmp_path):
    """Compact output leaves a carry branch and its step as bytes."""
    src = STEP.format(setup="CLC", op="ADC", branch="BCC", step="INC") + OUT + DELTAS
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8), 40), compact=True)
    assert idioms(info), info["idioms"]
    assert "if (" in T.body_of(c, "entry"), c


def test_byte_read_before_its_step(prefix, tmp_path):
    """A byte read before it is stepped past its wrap is still the low byte of a word step."""
    src = "entry:  LDA lo\n        STA $C002\n" + COUNTER["inc"].replace("entry:", "") + OUT
    c, _, info = T.check(
        prefix, tmp_path, src + "lo: .byte 0\nhi: .byte 0\nend:\n", T.entry_calls([0], 600)
    )
    assert idioms(info, add=1), info["idioms"]
    assert "if (" not in T.body_of(c, "entry"), c


def test_bytes_summed_into_a_word(prefix, tmp_path):
    """A byte a loop sums into, the byte above stepped on each carry, is a word sum."""
    src = """
entry:  LDX #7
        LDA #0
        STA hi
        CLC
loop:   ADC dlo,X
        BCC skip
        INC hi
        CLC
skip:   DEX
        BPL loop
        STA $C000
        LDA hi
        STA $C001
        RTS
"""
    c, _, info = T.check(prefix, tmp_path, src + DELTAS, T.entry_calls([0], 2))
    assert idioms(info, add=1), info["idioms"]
    assert "if (" not in T.body_of(c, "entry").split("for (")[1].split("if (v")[0], c


def test_shifted_byte_is_a_word_operand(prefix, tmp_path):
    """A byte shifted into two is the word it is shifted to where a word operation reads it."""
    src = """
entry:  AND #$07
        TAX
        LDA dlo,X
        ASL A
        STA t
        LDA #0
        ROL A
        STA t+1
        LDA lo
        SEC
        SBC t
        STA lo
        LDA hi
        SBC t+1
        STA hi
"""
    src += OUT + "t: .byte 0,0\n" + DELTAS
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8), 40))
    assert idioms(info, sub=1, shl=1), info["idioms"]
    assert shifts(c, "<<").count(1) == 1 and 7 not in shifts(c, ">>"), c


def test_word_stepped_twice(prefix, tmp_path):
    """A word stepped again, its low byte read between, is one sum of it, stored once."""
    body = COUNTER["inc"].replace("skip", "next") + "next:   LDA lo\n        STA $C002\n"
    src = body + COUNTER["inc"].replace("entry:", "") + OUT + "lo: .byte 0\nhi: .byte 0\nend:\n"
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls([0], 300))
    assert idioms(info, add=2, store=1), info["idioms"]
    body = T.body_of(c, "entry")
    assert "if (" not in body and body.count("R0[0] =") == 1, c


@pytest.mark.parametrize("low,high", [(0x33, 0x1A), (0xCD, 0xE5), (0xFF, 0xFF), (1, 0)])
def test_constant_added_to_a_table_word(prefix, tmp_path, low, high):
    """A constant added to a word read from tables replays whichever way its carry is read."""
    src = f"""
entry:  AND #$07
        TAX
        LDA alo,X
        CLC
        ADC #{low}
        STA $C000
        LDA ahi,X
        ADC #{high}
        STA $C001
        RTS
"""
    _, _, info = T.check(prefix, tmp_path, src + WORDS, T.entry_calls(range(8)))
    assert info["idioms"]["add"] + info["idioms"]["sub"] == 1, info["idioms"]


def test_shift_of_a_word_sum(prefix, tmp_path):
    """The low byte of a word sum shifted right a bit at a time is the sum shifted."""
    src = """
entry:  AND #$07
        TAX
        CLC
        LDA alo,X
        ADC blo,X
        STA lo
        LDA ahi,X
        ADC bhi,X
        LSR A
        ROR lo
        LSR A
        ROR lo
        LSR A
        ROR lo
        LDA lo
        STA $C000
        RTS
lo: .byte 0
"""
    c, _, info = T.check(prefix, tmp_path, src + WORDS, T.entry_calls(range(8)))
    assert (info["idioms"]["add"], info["idioms"]["shr"]) == (1, 1), info["idioms"]
    assert 3 in shifts(c, ">>") and not {1, 7} & set(shifts(c, "<<") + shifts(c, ">>")), c


@pytest.mark.parametrize(
    "back, left",
    [("SEC;SBC rate;STA lo;LDA hi;SBC #$00", 0), ("CLC;ADC rate;STA lo;LDA hi;ADC #$00", 1)],
)
def test_words_simplify_as_words(prefix, tmp_path, back, left):
    """A word stepped and stepped back is the word it was, twice stepped is one sum; no call
    that stood for its bytes is left."""
    steps = "LDA lo;CLC;ADC rate;STA $20;LDA hi;ADC #$00;STA $21;LDA $20;" + back.replace(
        "LDA hi", "LDA $21"
    )
    src = "entry:  " + "\n        ".join(steps.split(";")) + """
        STA hi
        STA $C001
        LDA lo
        STA $C000
        RTS
lo:     .byte $F0
hi:     .byte $12
rate:   .byte $35
end:
"""
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls([0], 20))
    body = T.body_of(c, "entry")
    assert "__" not in body
    assert ("rate" in body or "+" in body) == bool(left), body


@pytest.mark.parametrize("masked", [True, False])
def test_cutoff_sum(prefix, tmp_path, masked):
    """Only bounded low digits carry exactly once at eight."""
    src = f"""
entry:  AND #7
        TAX
        LDA alo,X
        {"AND #7" if masked else ""}
        STA $40
        LDA blo,X
        AND #7
        CLC
        ADC $40
        PHA
        AND #7
        STA alo,X
        PLA
        CMP #8
        LDA ahi,X
        ADC bhi,X
        STA ahi,X
        RTS
""" + WORDS
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8)))
    assert idioms(info, add=int(masked)), c
    if masked:
        body = T.body_of(c, "entry")
        assert body.count("<< 3") == 2 and body.count(">> 3") == 1, c
        joins = [
            {base.name for _, base, _ in query.subscripts(node)}
            for node in _binary(c)
            if node.op == "|"
        ]
        assert len(joins) == 2 and all(len(names) == 1 for names in joins), c
        assert joins[0].isdisjoint(joins[1]), c


@pytest.mark.parametrize(
    "operation,kind",
    [
        (
            "CLC;LDA alo,X;ADC blo,X;STA alo,X;LDY bhi,X;BMI over;INC top,X;over: LDA ahi,X;ADC #0",
            "add",
        ),
        ("LDY blo,X;STY $FB;CLC;LDA alo,X;ADC $FB;STA alo,X;LDA ahi,X;ADC $FB", "add"),
        ("SEC;LDA alo,X;SBC blo,X;STA alo,X;LDA ahi,X;SBC #0", "sub"),
        ("LDA blo,X;LSR A;LDA alo,X;ADC blo,X;STA alo,X;LDA ahi,X;ADC bhi,X", "add"),
        ("LDA alo,X;EOR #$FF;CLC;ADC #1;STA alo,X;LDA ahi,X;EOR #$FF;ADC #0", "sub"),
        ("LDA blo,X;EOR #$FF;SEC;ADC alo,X;STA alo,X;LDA bhi,X;EOR #$FF;ADC ahi,X", "sub"),
        ("CLC;LDA alo,X;ADC blo,X;STA alo,X;BCC skip;INC ahi,X;skip: LDA ahi,X", "add"),
    ],
    ids=["branch", "repeated", "borrow", "carry-in", "negate", "complement", "carry-branch"],
)
def test_split_word_forms(prefix, tmp_path, operation, kind):
    """The stored halves share a word operation over both carry outcomes."""
    body = "\n        ".join(operation.split(";"))
    src = f"""
entry:  AND #7
        TAX
        {body}
        STA ahi,X
        STA $C001
        LDA alo,X
        STA $C000
        RTS
top:    .byte 1,2,3,4,5,6,7,8
""" + WORDS
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8), n=3))
    assert idioms(info, **{kind: 1}), c
    assert shifts(c, ">>").count(8) == 1, c

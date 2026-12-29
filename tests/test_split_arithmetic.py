"""Lift and replay split word arithmetic with observable carry and both stored bytes."""

import re

import pytest
from pycparser import c_ast, c_parser
from wayward_eagle.c import query

import test_cgen as T
import test_wholeprog as W
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import wholeprog
from deity_informant.cgen import emit, reader

pytestmark = T.pytestmark

SPLIT = """
entry:  AND #$07
        TAX
        {setup}
        LDA leftlo,X
        {op} rightlo,X
        {low}
        LDA lefthi,X
        {op} righthi,X
        STA result+1
        {store}
        BCC clear
        STA $C002
clear:  LDA result
        STA $C000
        LDA result+1
        STA $C001
        RTS
"""
TABLES = """
leftlo: .byte $00,$FF,$00,$FF,$80,$00,$01,$FF
lefthi: .byte $00,$FF,$01,$00,$7F,$80,$00,$FF
rightlo: .byte $00,$01,$01,$FF,$80,$01,$FF,$FF
righthi: .byte $00,$00,$00,$00,$80,$80,$FF,$FF
result: .byte 0,0
end:
"""


@pytest.mark.parametrize("early", [True, False], ids=["early-store", "held-in-y"])
@pytest.mark.parametrize("setup,op", [("SEC", "SBC"), ("CLC", "ADC")])
def test_split_arithmetic(prefix, tmp_path, setup, op, early):
    """A low-byte carry can occur independently of the final carry."""
    src = SPLIT.format(
        setup=setup,
        op=op,
        low="STA result" if early else "TAY",
        store="" if early else "STY result",
    )
    c, _, _ = T.check(prefix, tmp_path, src + TABLES, T.entry_calls(range(8)))
    binary = _binary(c)
    assert sum(node.op in {"<", "<=", ">", ">="} for node in binary) == 1, c
    assert any(
        node.op == ">>" and isinstance(node.right, c_ast.Constant) and node.right.value == "8"
        for node in binary
    ), c


def _binary(c):
    preamble = (
        "typedef signed char int8_t; typedef unsigned char uint8_t;"
        "typedef unsigned short uint16_t;"
        "typedef unsigned int uint32_t;"
    )
    body = c_parser.CParser().parse(preamble + T.body_of(c, "entry")).ext[-1].body
    return [node for node in query.walk(body) if isinstance(node, c_ast.BinaryOp)]


COMPARE = """
entry:  AND #$07
        TAX
        SEC
        LDA leftlo,X
        SBC rightlo,X
        {reset}
        LDA lefthi,X
        SBC righthi,X
        BCC clear
        STX $C002
clear:  RTS
"""


@pytest.mark.parametrize("reset", ["", "SEC"], ids=["word", "discard-borrow"])
def test_compare_only(prefix, tmp_path, reset):
    """Clearing the borrow between subtractions reduces the comparison to high bytes."""
    src = COMPARE.format(reset=reset) + TABLES
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(range(8)))
    binary = _binary(c)
    assert sum(node.op in {"<", "<=", ">", ">="} for node in binary) == 1, c
    assert sum(node.op == "<<" for node in binary) == (0 if reset else 2), c
    assert not any(node.op in {"-", ">>"} for node in binary), c


def test_independent_subtractions(prefix, tmp_path):
    """Both low and high results remain observable across an explicit carry reset."""
    src = SPLIT.format(setup="SEC", op="SBC", low="STA result\n        SEC", store="")
    c, _, _ = T.check(prefix, tmp_path, src + TABLES, T.entry_calls(range(8)))
    binary = _binary(c)
    assert sum(node.op == "-" for node in binary) == 2, c
    assert not any(node.op in {"<<", ">>"} for node in binary), c


@pytest.mark.parametrize("branch", ["BCC", "BCS"])
def test_add_carry_only(prefix, tmp_path, branch):
    """The low carry matters at an unadjusted high sum of 255."""
    src = COMPARE.format(reset="").replace("SEC", "CLC").replace("SBC", "ADC")
    c, _, _ = T.check(
        prefix, tmp_path, src.replace("BCC", branch) + TABLES, T.entry_calls(range(8))
    )
    binary = _binary(c)
    assert sum(node.op in {"<", "<=", ">", ">="} for node in binary) == 1, c
    assert sum(node.op == "<<" for node in binary) == 2, c


def test_sum_indexes_next_operand(prefix, tmp_path):
    """The index wraps independently of the next byte and supplies its carry."""
    src = """
entry:  TAX
        CLC
        ADC #$40
        TAY
        TXA
        ADC #0
        TAX
        TYA
        ADC lookup,X
        STA $C000
        BCC clear
        STX $C001
clear:  RTS
lookup: .byte {data}
end:
"""
    src = src.format(data=",".join(f"${x:02X}" for x in range(255, -1, -1)))
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls([0, 1, 0x7F, 0xBF, 0xC0, 0xFE, 0xFF]))
    assert not any(node.op == "<<" for node in _binary(c)), c


@pytest.mark.parametrize("shift", ["LSR A", "ASL A"])
def test_carry_consumed_by_subtraction(prefix, tmp_path, shift):
    """A shifted-out bit feeds ADC and its carry feeds SBC without a word pair."""
    src = f"""
entry:  AND #$07
        TAX
        LDA leftlo,X
        {shift}
        ADC rightlo,X
        SBC #0
        STA $C000
        RTS
{TABLES}"""
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(range(8)))
    ops = [n.op for n in _binary(c)]
    assert "&&" not in ops and "||" not in ops, c
    assert "-" in ops, c


@pytest.mark.parametrize("branch", ["BCC", "BCS"])
@pytest.mark.parametrize("amount", [3, 129])
@pytest.mark.parametrize("store", ["", "STA $C000"])
def test_constant_carry_branch(prefix, tmp_path, branch, amount, store):
    """A folded constant boundary and a variable wrap test share one wide sum."""
    src = f"""
entry:  AND #7
        TAX
        LDA #{amount}
        CMP flags,X
        BEQ clear
        ADC values,X
        {store}
        {branch} clear
        STX $C001
clear:  RTS
flags:  .byte 0,0,0,0,255,255,255,255
values: .byte {','.join(str((x - amount) % 256) for x in (254,255,256,257)*2)}
end:
"""
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(range(8)))
    assert not any(n.op in ("&&", "||") for n in _binary(c)), c


@pytest.mark.parametrize("setup,op", [("SEC", "SBC"), ("CLC", "ADC")])
def test_compact_byte_chain(prefix, tmp_path, setup, op):
    """A subtraction whose borrow is read stays byte operations; an addition whose carry is
    read is one of words, the carry its comparison."""
    src = SPLIT.format(setup=setup, op=op, low="STA result", store="")
    c, _, _ = T.check(prefix, tmp_path, src + TABLES, T.entry_calls(range(8)), compact=True)
    assert sum(node.op == "<<" for node in _binary(c)) == (2 if op == "ADC" else 0), c
    assert op == "SBC" or re.search(r"if \(v\d+ < v\d+\)", c), c


@pytest.mark.parametrize("setup,op", [("SEC", "SBC"), ("CLC", "ADC")])
@pytest.mark.parametrize("store", ["state,X", "state+1,X"])
def test_word_delta(prefix, tmp_path, setup, op, store):
    """A low-byte update can precede the high read only for disjoint lanes."""
    src = f"""
entry:  AND #$06
        TAX
        {setup}
        LDA state,X
        {op} delta,X
        STA $C000
        STA {store}
        LDA state+1,X
        {op} #0
        STA state+1,X
        STA $C001
        RTS
state:  .byte 0,1,255,0,128,255,1,128
delta:  .byte 1,0,1,0,255,0,255,0
end:
"""
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(range(8), n=2))
    assert ("word(" in c) == (store == "state,X"), c


def test_reversed_addends(prefix, tmp_path):
    """Commuted high reads must preserve the logical state operand."""
    src = """
entry:  AND #$06
        TAX
        CLC
        LDA state,X
        ADC delta,X
        TAY
        LDA delta+1,X
        ADC state+1,X
        STA state+1,X
        STA $C001
        STY $C000
        TYA
        STA state,X
        RTS
state:  .byte 0,1,255,0,128,255,1,128
delta:  .byte 1,0,1,0,255,0,255,0
end:
"""
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8)))
    c = reader.Lift(c, info).bytewise
    pairs = [
        {base.name for _, base, _ in query.subscripts(node)}
        for node in _binary(c)
        if node.op == "|"
    ]
    assert sorted(map(len, pairs)) == [1, 2], c
    assert pairs[0].isdisjoint(pairs[1]), c


WIDE = """
entry:  ASL A
        TAX
        PHP
{load}
        PLP
{chain}
        LDA #$00
        ROL A
        STA $C000
{out}
        RTS
left:   .byte $00,$00,$FF,$FF,$FF,$FF,$00,$80,$00,$01,$FF,$00,$34,$12,$33,$12,$FF,$FF
right:  .byte $00,$00,$FF,$FF,$00,$00,$FF,$7F,$FF,$00,$00,$01,$33,$12,$34,$12,$FE,$FF
end:
"""


@pytest.mark.parametrize("n", [2, 3, 4])
@pytest.mark.parametrize("op", ["ADC", "SBC", "ROR", "ROL"])
def test_a_chain_with_a_live_carry_at_both_ends(prefix, tmp_path, op, n):
    """A chain of any length is computed in words, exact where a word and its carry-in wrap."""

    def each(text, order=range(n)):
        return "\n".join(" " * 8 + x.format(i=i) for i in order for x in text.split(";"))

    shift = op in ("ROR", "ROL")
    src = WIDE.format(
        load=each("LDA left+{i},X;STA $2{i};LDA right+{i},X;STA $3{i}"),
        chain=(
            each(op + " $2{i}", range(n)[:: 1 if op == "ROL" else -1])
            if shift
            else each("LDA $2{i};" + op + " $3{i};STA $2{i}")
        ),
        out=each("LDA $2{i};STA $C00{i}").replace("$C00", "$C01"),
    )
    cases = [x | c for x in range(8) for c in (0, 0x80)]
    c, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(cases))
    assert "uint32_t" not in T.body_of(c, "entry")


def test_each_byte_of_a_word_is_accessed_at_its_instruction():
    """A pointer's bytes read, stepped and stored as a word are accessed in the module at the
    instructions that did: what the facts prove of an instruction is of its own byte."""
    img, labels = W.assemble("""
entry:  LDX $02
r0:     LDA $E1
        CLC
        ADC #$02
w0:     STA $2001,X
r1:     LDA $E2
        ADC #$00
w1:     STA $2002,X
back:   RTS
end:
""")
    prog = wholeprog.lift(img, [labels["entry"]], [W.IO], loaded=(0x1000, labels["end"]))
    text = emit.emit(prog.functions, [(labels["entry"], "play")], False, 0)[0]
    for kind, sites in {"load": ("entry", "r0", "r1", "back"), "store": ("w0", "w1")}.items():
        at = re.findall(rf'memref\.{kind} [^\n]*%M\[[^\n]* loc\("(0x\w+)"', text)
        assert {int(x, 16) for x in at} == {labels[s] for s in sites}


def test_three_byte_accumulator(prefix, tmp_path):
    """One word supplies both low bytes and the carry entering the third byte."""
    src = """
entry:  AND #7
        TAX
        CLC
        LDA leftlo,X
        ADC rightlo,X
        STA leftlo,X
        LDA lefthi,X
        ADC righthi,X
        STA lefthi,X
        LDA top,X
        ADC rate,X
        STA top,X
        STA $C002
        LDA leftlo,X
        STA $C000
        LDA lefthi,X
        STA $C001
        RTS
top:    .byte 0,1,2,3,4,5,6,7
rate:   .byte 255,1,2,3,4,5,6,7
""" + TABLES
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(8), n=3))
    assert info["idioms"]["add"] == 1, c
    binary = _binary(c)
    assert sum(node.op == "<<" for node in binary) == 2, c
    assert sum(node.op == "<" for node in binary) == 1, c

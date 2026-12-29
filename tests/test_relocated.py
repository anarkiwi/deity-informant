"""Tables whose operands are bound by init and cursor loads across those tables."""

import pytest
from pycparser import CParser
from wayward_eagle.c import text

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from test_certified import plays, translated
from deity_informant.cgen import cursorsteps

RELOCATED = """
init:   TAX
        LDA low,X
        STA get+1
        STA put+1
        RTS
play:   LDX #$02
get:    LDA one,X
        CLC
        ADC #$01
put:    STA one,X
        STA $C000,X
        DEX
        BPL get
        RTS
low:    .byte lo(one),lo(two)
one:    .byte 1,2,3
two:    .byte 7,8,9
end:
"""


def _lift(prefix, src):
    labels, img, *out = translated(prefix, src, {})
    return labels, img, out[0]


def test_relocated_read_write(prefix, tmp_path):
    """Init patches the same table into the reader and writer."""
    labels, img, (c, _, info) = _lift(prefix, RELOCATED)
    assert "B0_IX" not in c and "selector_cell" not in c
    assert c.count("O0_0[v1]") == 2
    assert [r["store"] for r in info["relocations"] if r["recovered"]] == [False, True]
    for state, name in enumerate(("one", "two")):
        h = info["headers"][state]
        assert f"#define O0_0_ORG 0x{labels[name]:04X}" in h
        assert "#define B0_LEN 3" in h and "O0_0 ((uint8_t *)" in h
    plays(tmp_path, img, labels, c, info, 4)


CURSOR = """
init:   TAX
        LDA low,X
        STA $FB
        LDA high,X
        STA $FC
        LDA #0
        STA pos
        RTS
play:   LDY pos
        LDA ($FB),Y
        STA $C000
        INY
        LDA ($FB),Y
        STA $C001
        INY
        CPY #4
        BNE keep
        LDY #0
keep:   STY pos
        RTS
low:    .byte lo(one),lo(two)
high:   .byte hi(one),hi(two)
one:    .byte 1,2,3,4
two:    .byte 7,8,9,10
pos:    .byte 0
end:
"""
POINTER = """
init:   TAX
        LDA low,X
        STA $FB
        LDA high,X
        STA $FC
        RTS
play:   LDY #0
        LDA ($FB),Y
        STA $C000
        INC $FB
        BNE same
        INC $FC
same:   CMP #0
        BNE done
        LDA #lo(one)
        STA $FB
        LDA #hi(one)
        STA $FC
done:   RTS
low:    .byte lo(one),lo(two)
high:   .byte hi(one),hi(two)
one:    .byte 1,2,0
two:    .byte 7,8,0
end:
"""


@pytest.mark.parametrize("carry", [False, True])
def test_pointer_step(prefix, tmp_path, carry):
    """The local word steps once, preserving an unexercised carry as a trap."""
    src = POINTER
    if carry:
        src = src.replace("\none:", "\n        .byte " + ",".join(["0"] * 212) + "\none:")
    labels, img, (c, _, info) = _lift(prefix, src)
    assert ("data_at(O0_0, cursor0++)" if carry else "(uint8_t)++cursor0") in c
    assert ("trap(1)" in c) != carry
    assert ("cursor0 >> 8" in c) == carry
    plays(tmp_path, img, labels, c, info, 8)


def test_shared_position(prefix, tmp_path):
    """Two offsets into a sequence share the same backing."""
    labels, img, (c, _, info) = _lift(prefix, CURSOR)
    assert c.count("sequence_at(O0_0, ") == 2 and "O0_1" not in c
    plays(tmp_path, img, labels, c, info, 8)


@pytest.mark.parametrize("displacement", [3, 4])
def test_displaced_operand(prefix, tmp_path, displacement):
    """Adjacent slices share their offsets, but a gap is insufficient evidence."""
    src = RELOCATED.replace(
        "        STA put+1", f"        CLC\n        ADC #{displacement}\n        STA put+1"
    )
    src = src.replace("1,2,3", "1,2,3,4,5,6,7").replace("7,8,9", "7,8,9,10,11,12,13")
    labels, img, (c, _, info) = _lift(prefix, src)
    if displacement == 3:
        assert "O0_0[3 + v1]" in c and "B0_IX" not in c
    else:
        assert "B0_IX" in c and {r["reason"] for r in info["relocations"]} == {"ambiguous_extent"}
    plays(tmp_path, img, labels, c, info, 4)


@pytest.mark.parametrize("advance", ["++pos", "pos = pos + 1", "pos = other"])
def test_position_step(advance):
    """A peek stays a peek unless exactly its index advances, at the byte's own width."""

    src = f"""
    typedef unsigned char uint8_t;
    void play(uint8_t pos) {{
        uint8_t value = sequence_at(bytes, base, pos);
        {advance};
        use(value, pos);
    }}
    """
    fn = CParser().parse(src).ext[-1]
    row = cursorsteps.recover(fn, "sequence_at")[0]
    assert ("pos++" in text(fn)) == row["recovered"] == (advance != "pos = other")

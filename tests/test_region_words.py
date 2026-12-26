"""Words read of two adjacent bytes: which they are, and that one read twice is read once."""

import pytest

from pycparser import c_ast, c_parser

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

from deity_informant.cgen import pointers


def _word(i):
    return f"R0[{i}] | ((uint16_t)R0[{i + 1}] << 8)"


def _program(body):
    src = "typedef unsigned short uint16_t; unsigned char R0[6]; uint16_t sink;" + body
    return [n for n in c_parser.CParser().parse(src).ext if isinstance(n, c_ast.FuncDef)]


def test_only_little_endian_in_bounds():
    nodes = _program(
        f"void f(void) {{ sink={_word(2)}; sink={_word(5)}; "
        "sink=R0[3] | ((uint16_t)R0[1] << 8); sink=R0[0] | ((uint16_t)R0[1] << 7); }"
    )
    assert pointers.region_words(nodes, {"R0": 6}) == {("R0", 2)}
    assert not pointers.region_words(nodes, {})


@pytest.mark.parametrize("between, reads", [("STA $C002", 1), ("INC ptr", 2)])
def test_a_pointer_used_twice_is_read_once(prefix, tmp_path, between, reads):
    """Two loads through a pointer read it once, or again where a store between changes it."""
    src = f"""
ptr = $20
init:   LDA #lo(data)
        STA ptr
        LDA #hi(data)
        STA ptr+1
        RTS
entry:  LDY #0
        LDA (ptr),Y
        STA $C000
        {between}
        INY
        LDA (ptr),Y
        STA $C001
        INC ptr
        RTS
data:   .byte 1,2,3,4,5,6,7,8,9,10,11,12
end:
"""
    img, labels, loaded = T.assemble(src)
    c, _, _ = T.cgen.translate(
        img,
        [(labels["init"], "init"), (labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
    )
    body = T.body_of(c, "entry")
    assert body.count("<< 8") + body.count("word(") == reads, body

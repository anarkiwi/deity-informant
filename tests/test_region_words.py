"""Forward constant word slices across disjoint writes and helper calls."""

import pytest
from pycparser import c_ast, c_parser
from pycparser.c_generator import CGenerator

from deity_informant.cgen import pointers


def _word(i):
    return f"R0[{i}] | ((uint16_t)R0[{i + 1}] << 8)"


def _program(body):
    src = "typedef unsigned short uint16_t; unsigned char R0[6]; uint16_t sink;" + body
    return [n for n in c_parser.CParser().parse(src).ext if isinstance(n, c_ast.FuncDef)]


def _render(src):
    nodes = _program(src)
    pairs = pointers.region_words(nodes, {"R0": 6})
    pointers.propagate(nodes, pairs, set())
    return CGenerator().visit(nodes[-1])


def test_only_little_endian_in_bounds():
    nodes = _program(
        f"void f(void) {{ sink={_word(2)}; sink={_word(5)}; "
        "sink=R0[3] | ((uint16_t)R0[1] << 8); sink=R0[0] | ((uint16_t)R0[1] << 7); }"
    )
    assert pointers.region_words(nodes, {"R0": 6}) == {("R0", 2)}
    assert not pointers.region_words(nodes, {})


@pytest.mark.parametrize(
    "index,first,second",
    [
        ("0", True, True),
        ("2", False, True),
        ("3", False, False),
        ("4", True, False),
        ("i", False, False),
    ],
)
def test_intersecting_writes(index, first, second):
    text = _render(
        f"static void write(int i) {{ R0[{index}]++; }}"
        f"void f(int i) {{ uint16_t a={_word(2)}; uint16_t b={_word(3)}; "
        f"write(i); sink={_word(2)}; sink={_word(3)}; }}"
    )
    assert ("sink = a;" in text) == first
    assert ("sink = b;" in text) == second


def test_two_words_cross_private_call():
    text = _render(
        f"static void use(void) {{ uint16_t x={_word(1)}; uint16_t y={_word(3)}; sink=x+y; }}"
        f"void start(void) {{ uint16_t a={_word(1)}; uint16_t b={_word(3)}; R0[5]=0; use(); }}"
    )
    assert "use(a, b);" in text

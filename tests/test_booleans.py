"""Complements require proof from every private call site."""

import pytest
from pycparser import c_parser
from pycparser.c_generator import CGenerator

from deity_informant.cgen import booleans


def _rewrite(source):
    tree = c_parser.CParser().parse("typedef unsigned char uint8_t; " + source)
    booleans.simplify(tree.ext)
    return CGenerator().visit(tree)


def test_proven_flags():
    source = """
        static int carry(uint8_t a) { return 1 ^ a; }
        static int forward(uint8_t b) { uint8_t local=b; return carry(local); }
        int entry(uint8_t n) {
            uint8_t v = n > 3;
            return (v ^ 1) + forward(v) + forward(0) + carry(1) + ((n==2)^1);
        }
        """
    text = _rewrite(source)
    assert "return !a;" in text and "!v" in text and "n != 2" in text
    assert "static int carry(uint8_t a)" in text


@pytest.mark.parametrize("other", ["n", "2", "unknown()", "n & 3"])
def test_mixed_calls(other):
    source = f"""
        static int carry(uint8_t x) {{ return x ^ 1; }}
        int entry(uint8_t n) {{ return carry(n<8) + carry({other}); }}
        """
    text = _rewrite(source)
    assert "x ^ 1" in text


@pytest.mark.parametrize("change", ["x++;", "x = 2;", "escape(&x);"])
def test_mutations(change):
    source = f"""
        static int carry(uint8_t x) {{ {change} return x ^ 1; }}
        int entry(uint8_t n) {{ uint8_t x = !n; {change} return carry(1) + (x ^ 1); }}
        """
    text = _rewrite(source)
    assert text.count("x ^ 1") == 2


def test_opaque_callers():
    source = """
        static int hidden(uint8_t x) { return x ^ 1; }
        int (*address)(uint8_t) = hidden;
        int entry(uint8_t n) { return (n ^ 1) + hidden(1); }
        int run(void) { return entry(0); }
        """
    text = _rewrite(source)
    assert "x ^ 1" in text and "n ^ 1" in text


def test_preserve_types():
    source = """
        int entry(uint8_t n) {
            uint8_t flag = !n;
            return (flag ^ 1U) + (flag ^ 2) + ((!n) ^ 1);
        }
        """
    text = _rewrite(source)
    assert text.count("^") == 3


def test_shadowed_global():
    source = """
        uint8_t bit;
        int run(void) { { uint8_t bit = 1; use(bit); } return bit ^ 1; }
        """
    text = _rewrite(source)
    assert "bit ^ 1" in text

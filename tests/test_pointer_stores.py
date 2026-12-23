"""Forward words stored directly as adjacent low and high bytes."""

import pytest
from pycparser import c_parser
from pycparser.c_generator import CGenerator
from test_pointer_reads import LEAF, WORD, _forward

from deity_informant.cgen import pointers


def test_forward_direct_word_across_dispatch():
    source = (
        LEAF
        + "static void dispatch(void) { leaf(); }"
        + "void start(void) { uint16_t p=sink+1; R0[0]=p; R0[1]=p>>8; dispatch(); }"
    )
    text = _forward(source)
    assert "dispatch(p);" in text and "leaf(ptr_R0);" in text
    assert "R0[0] = p;" in text and "R0[1] = p >> 8;" in text
    assert text.count("R0[0]") == 1


@pytest.mark.parametrize(
    "stores",
    [
        "R0[0]=sink; R0[1]=p>>8;",
        "R0[0]=p; R0[1]=p>>7;",
        "R0[0]=p; R0[1]=sink>>8;",
        "R0[0]=p; R0[1]=p>>8; p++;",
        "R0[0]=p; R0[1]=p>>8; R0[0]=1;",
        "R0[0]=p; R0[1]=p>>8; voice[1]=0; R0[sink]=0;",
    ],
)
def test_inexact_or_invalidated_pair_keeps_read(stores):
    text = _forward(LEAF + f"void start(void) {{ uint16_t p=sink; {stores} leaf(); }}")
    assert "leaf();" in text and "uint16_t d = R0[0]" in text


def test_word_load_and_store_share_declaration_scope():
    other = WORD.replace("R0", "other")
    source = f"""
    typedef unsigned short uint16_t;
    void start(void) {{
        uint16_t p={WORD};
        other[0]=p;
        other[1]=p>>8;
        sink={WORD};
        result={other};
    }}
    """
    fn = c_parser.CParser().parse(source).ext[-1]
    pointers.propagate([fn], {"R0", "other"}, set())
    text = CGenerator().visit(fn)
    assert "sink = p;" in text and "result = p;" in text


@pytest.mark.parametrize("clobber", ["R0[1]=0;", "if (x) R0[0]=0;", "R0[x]=0;"])
def test_no_temporary_for_killed_sum(clobber):
    """A sum unavailable at the next read remains inline in the high store."""
    source = f"""
        void start(unsigned char x, unsigned char y) {{
            R0[0] = x+y;
            R0[1] = (uint16_t)((((uint16_t)y << 8) | x) + y) >> 8;
            {clobber}
            leaf();
        }}
        """
    text = _forward(LEAF + source)
    assert "word_R0" not in text and "leaf();" in text
    assert text.count(">> 8;") == 1

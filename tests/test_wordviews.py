"""A word may use held bytes, each read at its original control-flow position."""

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import text

from deity_informant.cgen import cnodes as cn, wordviews

TYPES = "typedef unsigned short uint16_t; typedef unsigned char uint8_t;"
JOIN = "return ((uint16_t)hi << 8) | lo;"


def _recover(body):
    fn = CParser().parse(f"{TYPES} uint16_t step(uint8_t i, uint8_t j) {{ {body} }}").ext[-1]
    for n in cn.walk(fn):
        if isinstance(n, c.ArrayRef) and n.name.name in ("lows", "highs"):
            cn.prov(n.name).access = ((10 if n.name.name == "lows" else 11,), False)
    (out,), rows = wordviews.recover([fn])
    return text(out), rows


def test_reads_stay_at_their_definitions():
    code, (row,) = _recover("""
        uint8_t lo = lows[i];
        if (!j) return 0;
        lows[i] = 0;
        uint8_t hi = highs[i];
        if (j > 2) trap(12);
        """ + JOIN)
    assert code.count("lows[i]") == 2 and code.count("highs[i]") == 1
    assert code.index("lows[i]") < code.index("return 0") < code.index("highs[i]")
    assert code.index("trap(12)") < code.index("word_join(lo, hi)")
    assert row["recovered"] and row["index"] == "i"
    assert (row["low"], row["high"]) == ("lows", "highs")
    assert row["evidence"]["low"] == {"temporary": "lo", "pcs": [10], "index": "i"}
    assert row["evidence"]["high"]["pcs"] == [11]


def test_alias_holds_byte_after_source_changes():
    code, (row,) = _recover("""
        uint8_t source = lows[i + 1];
        uint8_t lo;
        lo = source;
        source = 0;
        return lo | ((uint16_t)highs[i + 1] << 8);
        """)
    assert "word_join(lo, highs[i + 1])" in code
    assert row["evidence"]["high"]["temporary"] is None
    assert row["evidence"]["low"]["pcs"] == [10]


@pytest.mark.parametrize(
    "between",
    [
        "if (j) lo = other[i];",
        "if (j) ++i;",
        "for (; j; j--) lo++;",
        "if (j) edit(&lo);",
        "edit(&i);",
        "while (j) { ++i; if (!i) break; }",
        "if (j) { uint8_t i = 1; store(i); }",
    ],
)
def test_no_assumed_pair_across_possible_clobber(between):
    code, (row,) = _recover("uint8_t lo = lows[i];" + between + "uint8_t hi = highs[i];" + JOIN)
    assert not row["recovered"] and row["reason"] and "word_join" not in code


@pytest.mark.parametrize(
    "before",
    [
        "uint8_t lo = lows[i], hi = highs[j];",
        "uint8_t lo = lows[i], hi = lows[i];",
        "uint8_t lo = lows[f()], hi = highs[f()];",
        "uint8_t lo = lows[i++], hi = highs[i++];",
        "uint8_t lo; if (j) goto done; lo = lows[i]; done: ; uint8_t hi = highs[i];",
        "uint8_t lo = lows[i], hi = highs[i]; if (j) hi = 0;",
        "uint8_t lo = lows[i], hi = j;",
    ],
)
def test_missing_evidence_is_visible(before):
    code, (row,) = _recover(before + JOIN)
    assert not row["recovered"] and "word_join" not in code


def test_unrelated_shifts_are_ignored():
    _, rows = _recover("return ((uint16_t)j << 4) | i;")
    assert not rows


def test_a_shared_expression_requires_consistent_reaching_definitions():
    fn = CParser().parse(TYPES + """uint16_t step(uint8_t i) {
            uint8_t lo = lows[i], hi = highs[i];
            uint16_t first = ((uint16_t)hi << 8) | lo;
            hi = 0;
            return first;
        }""").ext[-1]
    items = fn.body.block_items
    items[-1].expr = items[2].init
    (out,), rows = wordviews.recover([fn])
    assert len(rows) == 2 and not any(row["recovered"] for row in rows)
    assert "word_join" not in text(out)

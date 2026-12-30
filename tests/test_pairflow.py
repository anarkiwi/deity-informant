"""Ordered storage pairs through branches, back edges and helper calls."""

import pytest
from pycparser import CParser
from wayward_eagle.c import text

from deity_informant.cgen import wordviews

TYPES = "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"
JOIN = "return ((uint16_t)hi << 8) | lo;"
BRANCH = """
    uint8_t lo, hi;
    if (i) { lo = a[i]; hi = b[i]; }
    else { hi = b[j]; lo = a[j]; }
"""


def _recover(body, helper=""):
    program = TYPES + helper + "uint16_t step(uint8_t i, uint8_t j) {" + body + "}"
    nodes, (row,) = wordviews.recover(CParser().parse(program).ext)
    return "".join(map(text, nodes)), row


@pytest.mark.parametrize(
    "body",
    [
        BRANCH,
        "uint8_t lo = a[i], hi = b[i]; if (j) { lo = a[j]; hi = b[j]; }",
        "uint8_t lo = a[i], hi = b[i]; while (j) { --j; hi = b[j]; lo = a[j]; }",
        BRANCH + "if (j) goto done; lo = a[0]; hi = b[0]; done: ;",
    ],
)
def test_every_path_supplies_the_same_columns(body):
    code, row = _recover(body + JOIN)
    assert row["composition"] == "paired"
    assert (row["low"], row["high"], row["index"]) == ("a", "b", None)
    assert "word_join(lo, hi)" in code


@pytest.mark.parametrize(
    "other",
    [
        "lo = b[j]; hi = a[j];",
        "lo = a[i]; hi = b[j];",
        "lo = a[j]; hi = c[j];",
        "lo = a[j]; ++j; hi = b[j];",
        "lo = a[j]; hi = b[j]; ++hi;",
        "lo = a[j]; hi = b[j]; mutate(&lo);",
        "lo = a[j];",
        "",
    ],
)
def test_partial_crossed_or_clobbered_path(other):
    code, row = _recover("uint8_t lo, hi; if (i) { lo=a[i]; hi=b[i]; } else {" + other + "}" + JOIN)
    assert not row["recovered"]
    assert "word_join" not in code


@pytest.mark.parametrize("back", ["hi = b[j];", "++lo;", "lo = c[j]; hi = b[j];"])
def test_loop_back_edge_must_preserve_pair(back):
    _, row = _recover(BRANCH + "while (j) { --j;" + back + "}" + JOIN)
    assert not row["recovered"]


@pytest.mark.parametrize("second", ["", "if (i) return read(hi, lo);"])
def test_merged_arguments_require_caller_consensus(second):
    helper = "static uint16_t read(uint8_t lo, uint8_t hi) {" + JOIN + "}"
    _, row = _recover(BRANCH + second + "return read(lo, hi);", helper)
    assert row["recovered"] == (not second)
    if not second:
        assert (row["low"], row["high"]) == ("a", "b")

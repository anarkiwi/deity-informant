"""A downstream join must account for the paths that skip and enter an update."""

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import flow

from deity_informant.cgen import cnodes as cn, wordviews

SEED = "uint8_t lo = delta; uint8_t hi = delta >> 8;"
UPDATE = "lo = next; hi = next >> 8;"


def _after(seed=SEED, step=UPDATE, after=""):
    fn = CParser().parse(f"""
        typedef unsigned char uint8_t;
        typedef unsigned short uint16_t;
        uint16_t step(uint8_t n, uint16_t a, uint16_t b) {{
            uint16_t delta = a - b;
            {seed}
            while (n) {{
                uint16_t next = (((uint16_t)hi << 8) | lo) >> 1;
                --n;
                {step}
            }}
            {after}
            return ((uint16_t)hi << 8) | lo;
        }}
    """).ext[-1]
    for node in cn.walk(fn):
        if wordviews.join(node):
            cn.prov(node).word_kind = "computed"
    (out,), rows = wordviews.recover([fn])
    assert isinstance(out.body.block_items[-1].expr, c.FuncCall)
    joins = [
        st
        for st in flow.build(fn.body).nodes
        if st is not None
        for n in cn.walk(st)
        if wordviews.join(n)
    ]
    return rows[joins.index(fn.body.block_items[-1])]["composition"]


@pytest.mark.parametrize(
    "seed",
    [
        SEED,
        "uint8_t hi = (uint8_t)((delta >> 8) + n + (a >= b)) >> 1; uint8_t lo = delta;",
        """uint16_t upper = delta >> 8;
    uint8_t lo, hi;
    if (a < b) { lo = delta; hi = upper; }
    else { lo = (uint8_t)delta ^ 255; hi = upper ^ 255; }""",
    ],
)
def test_loop_exit(seed):
    assert _after(seed, "hi = next >> 8; lo = next;") == "arithmetic"


@pytest.mark.parametrize(
    "seed, step, after",
    [
        ("uint8_t lo = a; uint8_t hi = b;", UPDATE, ""),
        ("uint8_t lo = delta; uint8_t hi = b >> 8;", UPDATE, ""),
        ("uint8_t lo, hi; if (n) { lo=delta; hi=delta>>8; }", UPDATE, ""),
        (SEED, "lo = next; if (a) hi = next >> 8;", ""),
        (SEED, "lo = next; hi = delta >> 8;", ""),
        (SEED, "lo = next; next = 0; hi = next >> 8;", ""),
        (SEED, UPDATE, "if (a) ++lo;"),
        (SEED, UPDATE, "if (a) hi = b;"),
        (SEED, UPDATE, "touch(&lo);"),
    ],
)
def test_exit_requires_both_halves(seed, step, after):
    assert _after(seed, step, after) == "unknown"

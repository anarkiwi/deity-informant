"""Record projections agree with direct loads on all reaching paths."""

from functools import cache

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import query

from deity_informant.cgen import returnpairs, wordviews

FIELDS = (("flag", "uint8_t"), ("first", "uint8_t"), ("second", "uint8_t"))
RECORDS = {FIELDS: "struct response"}
COPIES = "struct response r = next(i); uint8_t flag = r.flag; a = r.first; b = r.second;"


def _facts(
    *,
    other="return (struct response){0, x, y};",
    initial="a = lo[i]; b = hi[i];",
    copies=COPIES,
    change="",
    layout=True,
):
    src = f"""
    typedef unsigned char uint8_t;
    typedef unsigned short uint16_t;
    static struct response next(uint8_t i) {{
        uint8_t x = lo[i];
        uint8_t y = hi[i];
        if (i) return (struct response){{1, x, y}};
        {other}
    }}
    static void play(uint8_t i) {{
        uint8_t a = 0;
        uint8_t b = 0;
        {initial}
    again:
        use(a, b);
        uint16_t p = ((uint16_t)b << 8) | a;
        if (p) {{
            {copies}
            {change}
            goto again;
        }}
    }}
    """
    nodes = CParser().parse(src).ext
    analyse = cache(wordviews._analyse)
    found = returnpairs.recover(nodes, analyse, RECORDS if layout else None)
    cfg = analyse(nodes[-1])[0]
    uses = [
        i
        for i, st in enumerate(cfg.nodes)
        if (isinstance(st, c.FuncCall) and query.callee(st) == "use")
        or (isinstance(st, c.Decl) and st.name == "p")
    ]
    return [found.get(("play", i, "a", "b")) for i in uses]


def test_common_source_across_back_edge():
    assert _facts() == [("lo", "hi"), ("lo", "hi")]


@pytest.mark.parametrize(
    "options",
    [
        {"other": "return (struct response){0, y, x};"},
        {"other": "return (struct response){0, x, hi[i + 1]};"},
        {"other": "return (struct response){0};"},
        {"other": "return alternate(i);"},
        {"initial": "a = lo[i]; b = alt[i];"},
        {"initial": "if (i) { a = lo[i]; b = hi[i]; }"},
        {"copies": "struct response r = next(i); a = r.first;"},
        {"copies": "struct response r = next(i); a = r.second; b = r.first;"},
        {"copies": "struct response r = next(i); a = r.first; r = next(i); b = r.second;"},
        {"copies": "struct response r = next(i); a = r.first; r.second++; b = r.second;"},
        {"change": "if (i) ++a;"},
        {"change": "touch(&b);"},
        {"layout": False},
    ],
)
def test_missing_pair(options):
    assert _facts(**options) == [None, None]

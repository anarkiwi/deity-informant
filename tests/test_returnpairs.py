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


@pytest.mark.parametrize(
    "change,other,expected",
    [
        ("", "return (struct response){0, x, y};", ["b", "y"]),
        ("r = next(i);", "return (struct response){0, x, y};", []),
        ("touch(&r);", "return (struct response){0, x, y};", []),
        ("", "return (struct response){0, x};", []),
        ("", "return alternate(i);", []),
        ("", "return (struct response){.flag=0,.second=x,.first=y};", []),
    ],
)
def test_projection_producers(change, other, expected):
    nodes = CParser().parse(f"""
    typedef unsigned char uint8_t;
    static struct response next(uint8_t i) {{
        if(i) return (struct response){{1,a,b}};
        {other}
    }}
    void play(uint8_t i) {{
        struct response r = next(i);
        uint8_t low = r.first;
        {change}
        uint8_t high = r.second;
    }}
    """).ext
    got, _ = _project(nodes, "high")
    assert sorted(expr.name for _, _, expr in got) == expected


@pytest.mark.parametrize(
    "change,argument,source",
    [("", "x", "original"), ("x++;", "x", "x"), ("", "x+1", "x")],
)
def test_recursive_return_argument(change, argument, source):
    nodes = CParser().parse(f"""
    typedef unsigned char uint8_t;
    static struct response step(uint8_t x) {{
        {change}
        if (ready) return (struct response){{1,x,0}};
        return again({argument});
    }}
    static struct response again(uint8_t y) {{return step(y);}}
    void play(uint8_t original) {{
        struct response r = again(original);
        uint8_t low = r.first;
    }}
    """).ext
    ((_, _, expr),), calls = _project(nodes, "low")
    assert expr.name == source
    assert {(a, b) for a, _, b in calls} == {
        ("play", "again"),
        ("again", "step"),
        ("step", "again"),
    }


def _project(nodes, variable):
    analyse = cache(wordviews._analyse)
    reader = returnpairs.projections(nodes, analyse, RECORDS)
    fn = nodes[-1]
    cfg = analyse(fn)[0]
    j = next(
        i for i in cfg.order if isinstance(cfg.nodes[i], c.Decl) and cfg.nodes[i].name == variable
    )
    calls = set()
    return reader(fn, j, cfg.nodes[j].init, calls), calls

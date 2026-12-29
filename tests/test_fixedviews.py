"""Table provenance requires paired, bounded byte loads."""

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import query, text

from deity_informant.cgen import cnodes as cn, fixedviews, semantic

TYPES = "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"


def _plan(body, constants, spans, origins=None):
    fn = CParser().parse(TYPES + "int play(uint8_t i, uint8_t j) {" + body + "}").ext[-1]
    for n in query.walk(fn):
        if isinstance(n, c.ID) and n.name in constants:
            cn.prov(n).word_kind = "fixed"
        if isinstance(n, c.BinaryOp) and n.op == "|":
            cn.prov(n).word_kind = "computed"
        if isinstance(n, c.FuncCall) and query.callee(n) == "data_at" and origins:
            obj = n.args.exprs[0]
            if obj.name in origins:
                cn.prov(obj).origin = origins[obj.name]
    lanes = fixedviews.bind([fn], constants, spans)
    (out,), rows = semantic.recover([fn], {"play"}, lanes=lanes)
    return text(out), rows


@pytest.mark.parametrize(
    "index,base,between,matched",
    [
        ("i << 1", 101, "", True),
        ("i", 101, "", False),
        ("i", 356, "", True),
        ("i", 100, "", False),
        ("i", 356, "++x;", False),
        ("i", 357, "", False),
        ("i", 65535, "", False),
    ],
)
def test_bounded_pair(index, base, between, matched):
    code, rows = _plan(
        f"""
    uint8_t x = {index};
    uint8_t a = data_at(mem, x + low);
    {between}
    uint8_t b = data_at(mem, high + x);
    return data_at(out, (((uint16_t)b << 8) | a) + j);
    """,
        {"low": 100, "high": base},
        {"mem": (100, 612)},
    )
    assert [r["kind"] for r in rows["tables"]] == (
        ["table"] * 3 if matched else ["fixed", "fixed", "computed"]
    )
    assert code.count("sequence_at(") == (3 if matched else 0)
    assert rows["words"][0]["computed"] != matched


@pytest.mark.parametrize(
    "high,write,known", [(121, False, True), (120, False, False), (121, True, False)]
)
def test_certified_displaced_arrays(high, write, known):
    def origin(start, stop, store=False):
        return cn.Origin((1,), store, (0, 65535), frozenset(range(start, stop)), "", "")

    code, rows = _plan(
        """
    uint16_t p = (data_at(a, low + i) | ((uint16_t)data_at(b, high + i) << 8)) + delta;
    return data_at(other,p + j);
    """,
        {"low": 99, "high": high, "delta": 4096},
        {"a": (100, 121), "b": (122, 143)},
        {"a": origin(100, 121), "b": origin(high + 1, high + 22, write)},
    )
    assert ("sequence_at(other, p, j)" in code) == known
    if known:
        assert rows["tables"][-1]["table"] == ("a[low]", "b[high]", "delta")
    else:
        assert rows["tables"][-1]["kind"] == "displaced"


def test_index_must_be_shared():
    _, rows = _plan(
        """
    return data_at(mem, low+i) | ((uint16_t)data_at(mem, high+j)<<8);
    """,
        {"low": 100, "high": 356},
        {"mem": (100, 612)},
    )
    assert all(r["kind"] == "fixed" for r in rows["tables"])

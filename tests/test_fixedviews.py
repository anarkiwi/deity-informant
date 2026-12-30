"""Table provenance requires paired, bounded byte loads."""

from types import SimpleNamespace

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import query, text

from deity_informant.cgen import cnodes as cn, fixedviews, playloop, semantic, stateviews

TYPES = "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"


def _plan(body, constants, spans, origins=None, aliases=None, scalars=()):
    fn = CParser().parse(TYPES + "int play(uint8_t i, uint8_t j) {" + body + "}").ext[-1]
    for n in query.walk(fn):
        if isinstance(n, c.ArrayRef) and origins and n.name.name in origins:
            cn.prov(n.name).origin = origins[n.name.name]
        if isinstance(n, c.ID) and n.name in constants:
            cn.prov(n).word_kind = "fixed"
        if isinstance(n, c.BinaryOp) and n.op == "|":
            cn.prov(n).word_kind = "computed"
        if isinstance(n, c.FuncCall) and query.callee(n) == "data_at" and origins:
            obj = n.args.exprs[0]
            if obj.name in origins:
                cn.prov(obj).origin = origins[obj.name]
    lanes, arrays = fixedviews.bind([fn], constants, spans, aliases, scalars)
    (out,), rows = semantic.recover([fn], {"play"}, lanes=lanes, arrays=arrays)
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


def _origin(targets, write=False, slot="data", pc=42):
    return cn.Origin((pc,), write, (0, 65535), frozenset(targets), "", slot)


@pytest.mark.parametrize(
    "index,accepted", [("i & 3", True), ("i & 7", False), ("i++", False), ("2", False)]
)
def test_compound_bounds(index, accepted):
    code, _ = _plan(
        f"return data_at(m, low + ({index})) | ((uint16_t)data_at(m, high + ({index})) << 8);",
        {"low": 100, "high": 104},
        {"m": (100, 108)},
    )
    assert code.count("sequence_at(") == (2 if accepted else 0)


@pytest.mark.parametrize(
    "targets,accepted", [([101, 103], True), ([101, 102], False), ([101, 500], False)]
)
def test_certified_interleaving(targets, accepted):
    code, _ = _plan(
        "return data_at(a, low + pos) | ((uint16_t)data_at(b, high + pos) << 8);",
        {"low": 100, "high": 101},
        {"a": (100, 104), "b": (100, 104)},
        {"a": _origin([100, 102]), "b": _origin(targets)},
        scalars={"pos"},
    )
    assert code.count("sequence_at(") == (2 if accepted else 0)


@pytest.mark.parametrize(
    "addr,pc,slot,region,matched",
    [
        (251, 42, "pointer_high", "R", True),
        (252, 42, "pointer_high", "R", False),
        (251, 43, "pointer_high", "R", False),
        (251, 42, "data", "R", False),
        (251, 42, "pointer_high", "S", False),
        (253, 42, "pointer_high", "R", False),
    ],
)
def test_cross_view_pointer(addr, pc, slot, region, matched):
    code, rows = _plan(
        """
    uint16_t p = ((uint16_t)hi[k - 1] << 8) | data_at(lo, base);
    return data_at(other, p + j);
    """,
        {},
        {"R": (249, 253), "S": (249, 253)},
        {"lo": _origin([250], slot="pointer_low"), "hi": _origin([addr], slot=slot, pc=pc)},
        {"lo": {"region": "R"}, "hi": {"region": region}},
    )
    assert ("sequence_at(other, p, j)" in code) == matched
    assert "hi[k - 1]" in code and "data_at(lo, base)" in code
    if matched:
        assert rows["tables"][-1]["table"] == ("R[1]", "R[2]")


@pytest.mark.parametrize(
    "targets,extra,accepted",
    [
        ([101, 102, 103], "", True),
        ([101, 103], "", False),
        ([101], "", False),
        ([], "", False),
        ([104, 105], "", False),
        ([101, 102, 103], "data_at(R, overlap + i);", False),
    ],
)
def test_state_aliases(targets, extra, accepted):
    code, rows = _plan(
        "data_at(wr, dest + i) = data_at(rd, src + j);" + extra + "return 0;",
        {"dest": 100, "src": 100, "overlap": 102},
        dict.fromkeys(("R", "wr", "rd"), (100, 105)),
        {"wr": _origin(targets, True), "rd": _origin(targets), "R": _origin([103])},
        {"wr": {"region": "R"}, "rd": {"region": "R"}},
    )
    assert code.count("state_at(") == (2 if accepted else 0)
    assert all(row["kind"] == "fixed" for row in rows["tables"])
    if accepted:
        assert "state_at(wr, dest, i) = state_at(rd, src, j)" in code
        assert [row["storage"] for row in rows["tables"]] == [
            {"kind": "state", "region": "R", "offset": 1, "first_index": 1, "length": 3}
        ] * 2


@pytest.mark.parametrize(
    "address,high,matched",
    [
        ("word(a,i) + word(b,j)", 33, True),
        ("word(b,i) + word(a,j)", 33, True),
        ("word(a,i) + word(b,j)", 34, False),
        ("word(a,i) + word(a,j)", 33, False),
        ("word(a,i) + word(c,j)", 33, False),
        ("word(b,i) + word(b,j)", 33, False),
    ],
)
def test_positioned_word_address(address, high, matched):
    mod = SimpleNamespace(
        dobjs={
            8: ("a_lo", ("held", 0), set()),
            12: ("a_hi", ("held", 0), set()),
            30: ("b_lo", 1, set()),
            33: ("b_hi", 1, set()),
        },
        words={"a_lo": "a_hi", "b_lo": "b_hi", "c_lo": "c_hi"},
        element_cells={},
        calls_do={30: playloop.Cell(base=True, rates={1}, word=(30, high))},
    )
    fn = CParser().parse(TYPES + f"""
    int play(uint8_t i, uint8_t j) {{
        uint16_t p = {address};
        return data_at(bytes, p + i);
    }}""").ext[-1]
    fixedviews.bind([fn], {}, {}, roles=stateviews.word_roles(mod))
    (out,), rows = semantic.recover([fn], {"play"})
    assert ("sequence_at(bytes, p, i)" in text(out)) == matched
    assert rows["tables"][0]["table"] == (("a", "b") if matched else None)

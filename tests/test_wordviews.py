"""A word may use held bytes, each read at its original control-flow position."""

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import text

from deity_informant.cgen import cnodes as cn, fixedviews, rows as rowviews, wordviews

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


def test_adjacent_held_bytes_keep_load_order():
    code, (row,) = _recover("""
        uint8_t hi = lows[i + 1];
        lows[i + 1] = 0;
        uint8_t lo = lows[i];
        """ + JOIN)
    assert row["recovered"] and row["low"] == row["high"] == "lows"
    assert row["evidence"]["high"]["index"] == "i + 1"
    assert code.count("lows[") == 3 and "word_join(lo, hi)" in code


@pytest.mark.parametrize(
    "before",
    [
        "uint8_t lo = lows[i+1], hi = lows[i];",
        "uint8_t lo = lows[i], hi = lows[i+2];",
        "uint8_t lo = lows[i], hi = lows[(uint8_t)(i+1)];",
        "uint8_t lo = lows[i]; ++i; uint8_t hi = lows[i+1];",
        "uint8_t lo = lows[i]; if (j) lo = 0; uint8_t hi = lows[i+1];",
    ],
)
def test_unproved_adjacent_bytes(before):
    code, (row,) = _recover(before + JOIN)
    assert not row["recovered"] and "word_join" not in code


@pytest.mark.parametrize(
    "between, high, matched",
    [
        ("", "table1[i]", True),
        ("if (j) ++i;", "table1[i]", False),
        ("", "table0[i]", False),
        ("", "table1[j]", False),
        ("", "table2[i]", False),
        ("", "other[i]", False),
    ],
)
def test_row_fields(between, high, matched):
    fn = CParser().parse(TYPES + f"""
        uint16_t step(uint8_t i, uint8_t j) {{
            uint8_t lo = table0[i];
            {between}
            uint8_t hi = {high};
            {JOIN}
        }}""").ext[-1]
    for n in cn.walk(fn):
        if isinstance(n, c.ArrayRef) and n.name.name.startswith("table"):
            number = int(n.name.name[-1])
            cn.prov(n.name).row = (number & ~1, number % 2)
            cn.prov(n.name).access = ((10 + number,), False)
    nodes, _, _ = rowviews.access(
        [fn], {0: 2, 2: 2}, {f"table{i}": i for i in range(3)}, lambda *_: True
    )
    (out,), (row,) = wordviews.recover(nodes)
    assert row["recovered"] == matched
    assert ("word_join(lo, hi)" in text(out)) == matched
    if matched:
        assert (row["low"], row["high"]) == ("row0.f00", "row0.f01")
        assert row["evidence"]["high"]["pcs"] == [11]
        assert text(out).count("row0(i)") == 2


@pytest.mark.parametrize(
    "between,known", [("", True), ("++pos;", False), ("edit();", False), ("edit(&pos);", False)]
)
def test_stable_scalar_index(between, known):
    fn = CParser().parse(TYPES + f"""
    int step(void) {{
        uint8_t lo = lows[pos];
        {between}
        uint8_t hi = highs[pos];
        {JOIN}
    }}""").ext[-1]
    (result,), (row,) = wordviews.recover([fn], scalars={"pos"})
    assert row["recovered"] == known
    assert ("word_join(lo, hi)" in text(result)) == known


def _computed(body):
    fn = CParser().parse(f"{TYPES} uint16_t step(uint8_t i, uint8_t j) {{ {body} }}").ext[-1]
    for n in cn.walk(fn):
        if wordviews.join(n):
            cn.prov(n).word_kind = "computed"
    (out,), (row,) = wordviews.recover([fn])
    assert row["recovered"] and row["computed"]
    assert "word_join" in text(out)
    return row["composition"]


@pytest.mark.parametrize(
    "body, kind",
    [
        ("return ((uint16_t)i << 8) | i;", "repeated"),
        ("return ((uint16_t)i << 8) | j;", "unknown"),
        ("uint8_t lo = i, hi = lo;" + JOIN, "repeated"),
        ("uint8_t lo = data[i], hi = lo;" + JOIN, "repeated"),
        ("uint8_t lo = data[i]; ++data[i]; uint8_t hi = data[i];" + JOIN, "unknown"),
        ("uint8_t lo = i, hi = j; hi = ((uint16_t)hi << 8) | lo; return hi;", "unknown"),
        ("return ((uint16_t)i << 8) | (uint8_t)(j + 1);", "arithmetic"),
        ("uint8_t hi = i + (j < i); uint8_t lo = j;" + JOIN, "arithmetic"),
        ("uint8_t hi = a[i + 1]; uint8_t lo = b[j];" + JOIN, "unknown"),
        ("uint8_t hi = j; if (i) hi = j + 1; uint8_t lo = i;" + JOIN, "unknown"),
        ("uint8_t hi = i - j; uint8_t lo = j; touch(&hi);" + JOIN, "unknown"),
        ("uint16_t w = i + j; uint8_t hi = w >> 8; uint8_t lo = w;" + JOIN, "arithmetic"),
        ("uint8_t alt = i + j; uint8_t hi = alt; uint8_t lo = j;" + JOIN, "arithmetic"),
    ],
)
def test_computed_composition(body, kind):
    assert _computed(body) == kind


@pytest.mark.parametrize(
    "step, kind",
    [
        ("lo = next; hi = next >> 8;", "arithmetic"),
        ("hi = next >> 8; lo = next;", "arithmetic"),
        ("lo = next; hi = unrelated >> 8;", "unknown"),
        ("lo = next; next = 0; hi = next >> 8;", "unknown"),
        ("lo = next; if (i) hi = next >> 8; else hi = j;", "arithmetic"),
        ("lo = next; hi = j;", "unknown"),
        ("lo = next; ++hi;", "unknown"),
    ],
)
def test_split_word_feedback(step, kind):
    body = f"""
        uint8_t lo = i, hi = j;
        uint16_t unrelated = i + j;
        for (;;) {{
            uint16_t value = ((uint16_t)hi << 8) | lo;
            if (i--) return value;
            uint16_t next = value + 1;
            {step}
        }}
    """
    assert _computed(body) == kind


def test_storage_identity_takes_precedence():
    _, (paired,) = _recover("uint8_t lo = lows[i], hi = highs[i];" + JOIN)
    _, (missing,) = _recover("uint8_t lo = i, hi = i;" + JOIN)
    assert paired["composition"] == "paired"
    assert missing["composition"] is None


@pytest.mark.parametrize(
    "between, high_index, matched",
    [
        ("", "(uint8_t)(i + 1)", True),
        ("", "(uint8_t)(j + 1)", False),
        ("++i;", "(uint8_t)(i + 1)", False),
    ],
)
def test_held_lane_index(between, high_index, matched):
    fn = CParser().parse(TYPES + f"""
    uint16_t step(uint8_t i, uint8_t j) {{
        uint8_t lo = data_at(mem, left + (uint8_t)(i + 1));
        {between}
        uint8_t hi = data_at(mem, right + {high_index});
        {JOIN}
    }}""").ext[-1]
    bases = {"left": 0, "right": 256}
    for node in cn.walk(fn):
        if isinstance(node, c.ID) and node.name in bases:
            cn.prov(node).word_kind = "fixed"
        if wordviews.join(node):
            cn.prov(node).word_kind = "computed"
    lanes, _ = fixedviews.bind([fn], bases, {"mem": (0, 512)})
    _, (row,) = wordviews.recover([fn], lanes=lanes)
    assert row["composition"] == ("paired" if matched else "unknown")
    assert row["computed"] != matched

"""Sentinel-driven continuation preserves the original position expression."""

import pytest
from pycparser import CParser

from deity_informant.cgen import cnodes as cn, cursorviews, harness, lookaside


def _step(expression):
    types = "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"
    text = f"{types} int step(void) {{ return {expression}; }}"
    nodes, rows = cursorviews.recover(lookaside.addressed(CParser().parse(text).ext))
    return nodes[-1].body.block_items[0].expr, rows


@pytest.mark.parametrize(
    "expression",
    [
        "!data_at(o, base + (i + 1)) ? 0 : i + 1",
        "data_at(o, base + (i + 1)) == 0 ? 0 : i + 1",
        "0 != data_at(o, (i + 1) + base) ? i + 1 : 0",
        "o[(uint16_t)(base + (i + 1) - o_ORG)] ? i + 1 : 0",
    ],
)
def test_sentinel_step(expression):
    node, (row,) = _step(expression)
    assert row["recovered"] and row["function"] == "step"
    assert (row["table"], row["base"], row["cursor"], row["sentinel"], row["reset"]) == (
        "o",
        "base",
        "i",
        0,
        0,
    )
    assert cn.Printer([]).visit(node) == "cursor_next(o, base, i + 1, 0, 0)"
    assert node.coord.halves == (node.args.exprs[0],)


def test_nested_reset_and_unrelated_condition():
    node, rows = _step("data_at(o, a + i) ? i : (ok ? (data_at(p, b + j) ? j : 0) : 3)")
    assert [row["table"] for row in rows] == ["o", "p"]
    reset = node.args.exprs[-1]
    assert reset.cond.name == "ok" and reset.iftrue.name.name == "cursor_next"


def test_carried_position_and_provenance():
    body = "return data_at(o, source + next) == 0xFF ? 0xFF : next;"
    function = CParser().parse(f"int step(void) {{ {body} }}").ext[0]
    choice = function.body.block_items[0].expr
    access = choice.cond.left
    original = access.args.exprs[0]
    cn.prov(original).access = ((0xAB34,), False)
    cn.prov(access).halves = (original,)
    cn.prov(choice).rec = 9
    (rewritten,), (row,) = cursorviews.recover([function])
    assert row["sentinel"] == row["reset"] == 255
    assert row["pcs"] == [0xAB34]
    call = rewritten.body.block_items[0].expr
    assert call.name.name == "cursor_next" and call.coord.rec == 9
    assert call.coord.halves[0].coord.access == ((0xAB34,), False)


@pytest.mark.parametrize(
    "expression,reason",
    [
        ("data_at(o, a) ? i : 0", "address"),
        ("(data_at(o, a + i) & 1) ? i : 0", "predicate"),
        ("data_at(o, a + i) == n ? 0 : i", "sentinel"),
        ("data_at(o, a + i) ? j : 0", "different_position"),
        ("data_at(o, a + i++) ? i++ : 0", "unstable_position"),
        ("data_at(o, a + read()) ? read() : 0", "unstable_position"),
        ("data_at(o, a + i) ? i : (f(), 3)", "comma_expression"),
    ],
)
def test_rejected_probes(expression, reason):
    node, (row,) = _step(expression)
    assert not row["recovered"] and row["reason"] == reason
    original = CParser().parse(f"int f(void) {{ return {expression}; }}").ext[0]
    assert cn.key(original.body.block_items[0].expr) == cn.key(node)


@pytest.mark.parametrize("position,at_limit", [("i + 1", 256), ("(uint8_t)(i + 1)", 1037)])
def test_promotions_and_lazy_reset(tmp_path, position, at_limit):
    expression = f"data_at(o, origin() + ({position})) == 0 ? restart() : {position}"
    node, (row,) = _step(expression)
    assert row["recovered"]
    src = tmp_path / "cursor.c"
    src.write_text(
        """
#include <stdint.h>
static uint8_t bytes[258] = {[2]=1, [257]=1};
#define o (bytes + 1)
#define o_ORG 65535
static int bases, resets;
static uint16_t origin(void) { ++bases; return 65535; }
static int restart(void) { ++resets; return 37; }
"""
        + cursorviews.MACROS["cursor_next"]
        + "\n"
        + "".join(
            f"int {name}(uint8_t i) {{ bases = resets = 0; int value = {body};"
            " return value + 1000 * resets + 10000 * bases; }\n"
            for name, body in (
                ("step", cn.Printer([]).visit(node)),
                ("bytewise", cursorviews.spelled("o", "origin()", position, "0", "restart()")),
            )
        )
    )
    lib = harness.build(src, src.with_suffix(".so"))
    for step in (lib.step, lib.bytewise):
        assert [step(i) for i in (0, 1, 255)] == [10001, 11037, 10000 + at_limit]

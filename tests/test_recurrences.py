"""Counted word loops, wraparound and both memory and local back edges."""

import pytest
from pycparser import CParser
from pycparser.c_generator import CGenerator
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

from deity_informant.cgen import cnodes as cn, recurrences


@T.pytestmark
@pytest.mark.parametrize(
    "update, op",
    [
        ("ASL lo\n        ROL hi", "<< a"),
        ("LSR hi\n        ROR lo", ">> a"),
        (
            """LDA lo
        CLC
        ADC step
        STA lo
        LDA hi
        ADC step+1
        STA hi""",
            "*",
        ),
    ],
)
def test_counted_word(prefix, tmp_path, update, op):
    """Replay each count including zero (256 turns) and overshifts."""
    src = f"""entry:  TAY
        LDA #$40
        STA lo
        LDA #$11
        STA hi
again:  {update}
        DEY
        BNE again
        LDA lo
        STA $C000
        LDA hi
        STA $C001
        RTS
lo: .byte 0
hi: .byte 0
step: .byte 7,3
end:
"""
    output, _, _ = T.check(prefix, tmp_path, src, T.entry_calls(range(256)))
    body = T.body_of(output, "entry")
    assert "for (" not in body and op in body


LOOP = """
    uint8_t lo = 1, hi = 2;
    uint16_t word = 0, top = 0;
    for (;;) {
        word = (((uint16_t)hi << 8) | lo) + rate;
        top = word >> 8;
        if (count == 1) { break; }
        hi = top;
        count = count - 1;
        lo = word;
    }
    return word;
"""


def _rewrite(body, aliases=None):
    unit = CParser().parse(
        "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"
        "uint16_t step(uint8_t count, uint8_t rate) {" + body + "}"
    )
    recurrences.recover(unit.ext, set(), aliases, constants={"K"})
    return CGenerator().visit(unit.ext[-1])


@pytest.mark.parametrize("expr", ["rate", "3", "((uint16_t)K << 8 | rate)"])
def test_local(expr):
    result = _rewrite(LOOP.replace("+ rate", "- " + expr))
    assert "for (" not in result and " * " in result and "count = 1" not in result


def test_counter_live_at_exit():
    result = _rewrite(LOOP.replace("return word;", "return word + count;"))
    assert "for (" not in result and "count = 1" in result


def test_live_out():
    body = LOOP.replace("return word;", "if (rate) hi = 3; else hi = top; return hi;")
    assert "for (" not in _rewrite(body)
    assert "for (" in _rewrite(body.replace("else hi = top;", ""))


def test_shared_storage():
    body = (
        LOOP.replace("lo = 1, ", "")
        .replace("lo = word;", "")
        .replace("if (count", "lo = word; if (count")
    )
    aliases = {"lo": {"address": 100, "indexed": False}}
    assert "for (" not in _rewrite(body, aliases)
    assert "for (" in _rewrite(body)
    body = (
        body.replace("uint8_t hi = 2;", "")
        .replace("hi = top;", "")
        .replace("lo = word;", "lo = word; hi = top;")
    )
    assert "for (" in _rewrite(body, aliases | {"hi": aliases["lo"]})


@pytest.mark.parametrize(
    "before,after",
    [
        ("+ rate", "+ count"),
        ("+ rate", "+ word"),
        ("+ rate", "+ top"),
        ("+ rate", "+ sample()"),
        ("+ rate", "+ unknown"),
        ("+ rate", "<< 2"),
        ("top = word >> 8;", "top = word >> 7;"),
        ("uint8_t lo", "volatile uint8_t lo"),
        ("for (;;)", "escape(&lo); for (;;)"),
        ("for (;;)", "for (;count;)"),
        ("top = word >> 8;", "tick(); top = word >> 8;"),
        ("count == 1", "count == 0"),
        ("count - 1", "count - 2"),
        ("lo = word;", "lo = top;"),
        ("lo = word;", "consume(word);"),
        ("break;", "continue;"),
        ("break;", "entry: break;"),
        ("return word;", "return lo;"),
        ("hi << 8", "hi << 7"),
        ("top = word >> 8;", "count = word >> 8;"),
        ("hi = top;", "count = top;"),
        ("+ rate", "+ ((uint16_t)top << 8 | rate)"),
    ],
)
def test_reject(before, after):
    assert "for (" in _rewrite(LOOP.replace(before, after))


SWEEP = """
    if (up[i]) {
        uint16_t a = word(p, i) + rate;
        word_set(p, i, a);
    } else {
        uint16_t b = word(p, i) - rate;
        word_set(p, i, b);
    }
"""


def test_sweep():
    unit = CParser().parse("typedef unsigned short uint16_t; void step(void) {" + SWEEP + "}")
    fd = unit.ext[-1]
    branch = fd.body.block_items[0]
    for pc, arm in enumerate((branch.iftrue, branch.iffalse), start=8):
        decl, store = arm.block_items
        for write, call in enumerate((decl.init.left, store)):
            low = cn.ident("p_lo")
            at = cn.prov(low)
            at.origin = cn.Origin((pc,), bool(write), (1, 2), frozenset(), "sweep", "data")
            at.access = ((pc,), bool(write))
            cn.prov(call).halves = (low, cn.ident("p_hi"))
    recurrences.recover(unit.ext, set())
    decl, store = fd.body.block_items[0].block_items
    for write, call in enumerate((decl.init.left, store)):
        site = call.coord.halves[0].coord
        assert site.access == ((8,), bool(write))
        assert site.also == (((9,), bool(write)),)
        assert site.origin.pcs == (8,) and site.companions[0].pcs == (9,)
    result = CGenerator().visit(fd)
    assert result.count("word_set(") == 1
    step = decl.init.right
    assert step.iftrue.name == "rate" and step.iffalse.op == "-"
    assert cn.cast_type(step.iffalse.expr) == "uint16_t"


def test_split_sweep():
    body = SWEEP
    for name in ("a", "b"):
        body = body.replace(f"word_set(p, i, {name});", f"p_lo[i] = {name}; top = {name} >> 8;")
    output = _rewrite(body)
    assert output.count("p_lo[i]") == 1 and output.count("top =") == 1 and "?" in output


@pytest.mark.parametrize(
    "before,after",
    [
        ("- rate", "- other"),
        ("- rate", "+ rate"),
        ("up[i]", "next()"),
        ("up[i]", "up[i++]"),
        ("up[i]", "a"),
        ("word_set(p, i, b)", "word_set(other,i,b)"),
        ("word_set(p, i, b)", "goto done"),
        ("uint16_t b", "uint8_t b"),
        ("word(p, i) -", "word(p, j) -"),
        ("rate;", "get_rate();"),
    ],
)
def test_distinct_sweeps(before, after):
    assert "if (" in _rewrite(SWEEP.replace(before, after))

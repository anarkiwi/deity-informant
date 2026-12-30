"""Adjacency after narrowing index arithmetic."""

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import flow

from deity_informant.cgen import cnodes as cn, indexproof


def _probe(body, lo, hi):
    fn = CParser().parse(f"""
        typedef unsigned char uint8_t;
        typedef unsigned short uint16_t;
        void probe(uint8_t x) {{
            {body}
            pair({lo}, {hi});
        }}""").ext[-1]
    _, own = cn.local_decls(fn)
    cfg = flow.build(fn.body)
    vertex = next(
        i
        for i in cfg.order
        if isinstance(cfg.nodes[i], c.FuncCall) and cfg.nodes[i].name.name == "pair"
    )
    indices = indexproof.Indices(cfg, {d.name for d in own})
    return indices, vertex, cfg.nodes[vertex].args.exprs


def _check(body, lo="(uint16_t)(i-2)", hi="(uint16_t)(i-1)"):
    indices, vertex, args = _probe(body, lo, hi)
    return indices.adjacent(vertex, *args)


def test_shift_excludes_odd_wrap_point():
    assert _check("uint8_t i = x << 1;")
    assert _check("uint8_t i; i = x << 1; if (x) observe(i);")
    assert _check("uint8_t i = 2;")
    assert _check("uint8_t i = x & 127;", "(uint8_t)i", "(uint8_t)(i+1)")


@pytest.mark.parametrize(
    "body",
    [
        "uint8_t i = x << 1; if(x) ++i;",
        "uint8_t i = x << 1; touch(&i);",
        "uint8_t i = x << 1; while(x--) i++;",
        "uint8_t i; if(x) i = x << 1;",
        "uint8_t i = x << 1; if(x) i = x << 2;",
        "uint8_t i = 1;",
        "uint8_t i = x;",
        "uint8_t i = x | 1;",
        "uint8_t i = x << x;",
    ],
)
def test_unavailable_or_unproved_index(body):
    assert not _check(body)


@pytest.mark.parametrize(
    "lo, hi",
    [
        ("(uint16_t)(i-1)", "(uint16_t)i"),
        ("(uint16_t)(i-2)", "(uint8_t)(i-1)"),
        ("(uint16_t)(i-2)", "(uint16_t)(x-1)"),
        ("(uint16_t)(i-2)", "(uint16_t)i"),
        ("(uint16_t)(i-1)", "(uint16_t)(i-2)"),
        ("(uint16_t)(i-x)", "(uint16_t)(i-1)"),
        ("i", "i+1"),
    ],
)
def test_no_proof_across_wrap_or_mismatched_offsets(lo, hi):
    assert not _check("uint8_t i = x << 1;", lo, hi)


@pytest.mark.parametrize(
    "lo, hi, equal",
    [
        ("(uint8_t)(x - 2)", "(uint8_t)(254 + x)", True),
        ("x + 2", "1 + (x + 1)", True),
        ("(uint8_t)(x - 2)", "(uint16_t)(x - 2)", False),
        ("(uint8_t)(x - 2)", "x - 2", False),
        ("(uint8_t)(x + 1) + 1", "(uint8_t)(x + 2)", False),
        ("x - 1u", "x - 1", False),
    ],
)
def test_offset_identity(lo, hi, equal):
    _, _, (a, b) = _probe("", lo, hi)
    assert (indexproof.key(a) == indexproof.key(b)) == equal


@pytest.mark.parametrize(
    "body, expr, expected",
    [
        ("uint8_t i = x << 1;", "i", (0, 254)),
        ("uint8_t i = x << 1;", "(uint8_t)(i - 2)", (0, 255)),
        ("uint8_t i = read() & 240; uint8_t j = i >> 3;", "j", (0, 30)),
        ("uint8_t i = x & 15; uint8_t j = i << 1; i = 200;", "j + 2", (2, 32)),
        ("uint8_t i = x & 15; if (x) ++i;", "i", (0, 255)),
        ("uint8_t i = x & 15; while (x--) i++;", "i", (0, 255)),
        ("uint8_t i = 254;", "(uint8_t)(i+5)", (3, 3)),
        ("uint8_t i = 2;", "i - 3", (-1, -1)),
        ("uint8_t i = 2;", "(uint16_t)i - 3", (-1, 65535)),
        ("uint8_t i = 3; touch(&i);", "i", None),
        ("", "x + 1", (1, 256)),
        ("", "(x & 7) << 1", (0, 14)),
        ("", "x >> x", None),
        ("", "x << 8", None),
        ("", "x / 2", None),
        ("", "x++", None),
        ("", "table[x]", None),
    ],
)
def test_bounds(body, expr, expected):
    indices, vertex, (index, _) = _probe(body, expr, "0")
    assert indices.bounds(vertex, index) == expected


def test_compound_parity():
    indices, vertex, (a, b) = _probe("uint8_t i = x << 1;", "(uint8_t)(i-2)", "(uint8_t)(i-1)")
    assert indices.even(vertex, a)
    assert not indices.even(vertex, b)

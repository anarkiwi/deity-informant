"""Adjacency after narrowing index arithmetic."""

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import flow

from deity_informant.cgen import cnodes as cn, indexproof


def _check(body, lo="(uint16_t)(i-2)", hi="(uint16_t)(i-1)"):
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
    return indices.adjacent(vertex, *cfg.nodes[vertex].args.exprs)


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

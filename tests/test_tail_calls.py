"""Shared calls at exits of outlined C functions."""

import pytest
from pycparser import CParser, c_ast

from deity_informant.cgen import cnodes as cn
from deity_informant.cgen.statements import join_tail_calls


def _function(body):
    return CParser().parse(f"void run(int index) {{ {body} }}").ext[0]


def test_nested_tail_preserves_effects():
    fd = _function("""
        if (enabled) {
            if (ready) {
                tick();
                emit(index, data[index] & 254);
                return;
            }
            advance();
            --counter;
        } else reset();
        emit(index, data[index]);
    """)
    join_tail_calls(fd, {"emit"})
    flag, outer, call = fd.body.block_items
    assert flag.init.value == "0"
    (inner,) = outer.iftrue.block_items
    tick, select = inner.iftrue.block_items
    assert tick.name.name == "tick" and outer.iffalse.name.name == "reset"
    assert select.lvalue.name == flag.name and select.rvalue.value == "1"
    advance, decrement = inner.iffalse.block_items
    assert advance.name.name == "advance" and decrement.op == "--"
    index, value = call.args.exprs
    assert call.name.name == "emit" and index.name == "index"
    assert isinstance(value, c_ast.TernaryOp) and value.cond.name == flag.name
    assert value.iftrue.op == "&" and value.iftrue.right.value == "254"
    assert cn.key(value.iftrue.left) == cn.key(value.iffalse)


@pytest.mark.parametrize(
    "body",
    [
        "if (x) { int v = 2; emit(i, v + 1); return; }",
        "if (x) { emit(i, v + 1); return; } else update();",
        "if (x) { emit(i, v + 1); return; } update();",
        "if (x) { emit(j, v + 1); return; }",
        "if (x) { emit(i, read()); return; }",
        "if (x) { emit(i, v); return; }",
        "if (x) { other(i, v + 1); return; }",
        "if (x) { label: update(); emit(i, v + 1); return; }",
        "int alternate; if (x) { emit(i, v + 1); return; }",
        "if (x) { while (y) { emit(i, v + 1); return; } }",
    ],
)
def test_keep_distinct_exits(body):
    fd = _function(body + "emit(i, v);")
    before = cn.key(fd)
    join_tail_calls(fd, {"emit"})
    assert cn.key(fd) == before

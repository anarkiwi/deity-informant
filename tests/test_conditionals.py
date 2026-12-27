"""Status guards and conditional assignments in generated functions."""

import itertools
import random
import subprocess
from types import SimpleNamespace

import pytest
from pycparser import c_ast

from deity_informant.cgen import cfunc, cnodes as cn, exprs, statements


def _branch(yes, no):
    return c_ast.If(cn.call("choose"), c_ast.Compound([yes]), c_ast.Compound([no]))


def _rewrite(items, params=(), outer=None):
    fd = cn.define(cn.function("play", "void", params), items)
    statements.conditionals(fd, outer or {})
    return fd.body.block_items


def test_status_call_remains_a_separate_guard():
    inner = cn.marked(cn.when(cn.call("second"), [cn.call("emit")]), 0)
    outer = cn.when(cn.call("first"), [inner])
    before = cn.key([outer])
    (got,) = _rewrite([outer])
    assert cn.key([got]) == before
    assert cn.rec_of(got.iftrue.block_items[0]) == 0


@pytest.mark.parametrize("otherwise", ["inner", "outer", "sibling"])
def test_guard_with_independent_work_is_preserved(otherwise):
    inner = cn.when(cn.call("second"), [cn.call("emit")])
    outer = cn.when(cn.call("first"), [inner])
    if otherwise == "sibling":
        outer.iftrue.block_items.append(cn.call("extra"))
    else:
        branch = inner if otherwise == "inner" else outer
        branch.iffalse = c_ast.Compound([cn.call("extra")])
    before = cn.key([outer])
    assert cn.key(_rewrite([outer])) == before


@pytest.mark.parametrize("scope", ["local", "param", "outer"])
@pytest.mark.parametrize("ctype", ["uint8_t", "uint16_t"])
def test_assignment_selects_only_the_chosen_operand(scope, ctype):
    params = [("v", ctype)] if scope == "param" else []
    outer = {"v": cn.type_decl(ctype, "v")} if scope == "outer" else {}
    items = [cn.decl("v", ctype)] if scope == "local" else []
    branch = _branch(cn.assign("v", cn.call("read_a")), cn.assign("v", cn.call("read_b")))
    got = _rewrite([*items, branch], params, outer)
    value = c_ast.TernaryOp(cn.call("choose"), cn.call("read_a"), cn.call("read_b"))
    assert cn.key(got) == cn.key([*items, cn.assign("v", value)])


def test_assignment_records_follow_their_own_operands():
    yes = cn.marked(cn.assign("v", cn.const(2)), 0)
    no = cn.marked(cn.assign("v", cn.const(3)), 1)
    (store,) = _rewrite([_branch(yes, no)], [("v", "uint8_t")])
    choice = store.rvalue
    assert (cn.rec_of(choice.iftrue), cn.rec_of(choice.iffalse)) == (0, 1)


@pytest.mark.parametrize(
    "ctype,yes,no",
    [
        ("int8_t", cn.assign("v", cn.const(1)), cn.assign("v", cn.const(2))),
        ("int16_t", cn.assign("v", cn.const(1)), cn.assign("v", cn.const(2))),
        ("uint8_t", cn.assign("v", cn.const(1)), cn.assign("w", cn.const(2))),
        (
            "uint8_t *",
            cn.assign(cn.index("v", cn.const(0)), cn.const(1)),
            cn.assign(cn.index("v", cn.const(0)), cn.const(2)),
        ),
        (
            "uint8_t",
            c_ast.Assignment("+=", cn.ident("v"), cn.const(1)),
            cn.assign("v", cn.const(2)),
        ),
    ],
)
def test_ineligible_assignments_keep_both_branches(ctype, yes, no):
    branch = _branch(yes, no)
    before = cn.key([branch])
    assert cn.key(_rewrite([branch], [("v", ctype), ("w", "uint8_t")])) == before


def test_other_work_in_a_choice_arm_stays_conditional():
    branch = _branch(cn.assign("v", cn.const(1)), cn.assign("v", cn.const(2)))
    branch.iffalse.block_items.append(cn.call("emit"))
    before = cn.key([branch])
    assert cn.key(_rewrite([branch], [("v", "uint8_t")])) == before


def test_evaluation_order_and_unsigned_conversion(tmp_path):
    """The skipped guard and unselected operand must never run."""
    guard = cn.when(cn.call("first"), [cn.when(cn.call("second"), [cn.call("emit")])])
    branch = _branch(cn.assign("v", cn.call("yes")), cn.assign("v", cn.call("no")))
    fd = cn.define(cn.function("play", "void", []), [guard, branch])
    statements.conditionals(fd, {"v": cn.type_decl("uint8_t", "v")})
    text, _ = cn.render([fd], [])
    source = (
        """
#include <stdint.h>
static unsigned trace, flags;
static uint8_t v;
static int first(void) { trace = trace * 10 + 1; return flags & 1; }
static int second(void) { trace = trace * 10 + 2; return flags & 2; }
static void emit(void) { trace = trace * 10 + 3; }
static int choose(void) { trace = trace * 10 + 4; return flags & 4; }
static int yes(void) { trace = trace * 10 + 5; return -1; }
static unsigned no(void) { trace = trace * 10 + 6; return 258u; }
"""
        + text
        + """
int main(void) {
    const unsigned expected[] = {146, 1246, 146, 12346, 145, 1245, 145, 12345};
    for (flags = 0; flags < 8; ++flags) {
        trace = 0;
        play();
        if (trace != expected[flags] || v != ((flags & 4) ? 255 : 2)) return 1;
    }
    return 0;
}
"""
    )
    exe = tmp_path / "play"
    subprocess.run(
        ["gcc", "-std=c99", "-O2", "-x", "c", "-", "-o", exe], input=source, text=True, check=True
    )
    subprocess.run([exe], check=True)


@pytest.mark.parametrize("seed", range(40))
def test_parallel_copies_take_every_value_before_any_is_written(seed):
    rng = random.Random(seed)
    names = rng.sample("abcdefgh", rng.randint(1, 8))
    copies = [(n, rng.sample("abcdefgh", 2)) for n in names]
    values = {
        str(i): exprs.E(cn.binop("^", *map(cn.ident, r)), refs=frozenset(r))
        for i, (_, r) in enumerate(copies)
    }
    fn = SimpleNamespace(
        var_of=lambda a, _: a,
        ex=lambda v, _: values[v],
        f=SimpleNamespace(width=lambda _: 8),
        fresh=lambda _, n=itertools.count(): f"t{next(n)}",
    )
    out = []
    cfunc.CFunc.assign(fn, [(n, str(i), None) for i, (n, _) in enumerate(copies)], out)
    state = {n: 1 << i for i, n in enumerate("abcdefgh")}
    want = state | {n: state[x] ^ state[y] for n, (x, y) in copies}

    def value(e):
        return state[e.name] if isinstance(e, c_ast.ID) else value(e.left) ^ value(e.right)

    for st in out:
        state[st.lvalue.name] = value(st.rvalue)
    assert {n: state[n] for n in want} == want

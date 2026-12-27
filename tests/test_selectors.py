"""Selector outcomes and arm ordering under mutually exclusive conditions."""

from itertools import count
from types import SimpleNamespace

import pytest

from deity_informant.cgen import structure


def test_selector_outcomes():
    conds = structure.Conds()
    try:
        st = structure.Structurer(conds)
        a, b, c = (conds.sel("x", v) for v in (9, 5, 1))
        assert st.atoms(~a & ~b) == ("x", [1, None])
        assert st.atoms(a & b) == ("x", [])
        assert st.atoms(a | c) == ("x", [9, 1])
        assert st.atoms(a | conds.sel("y", 9)) is None
        conds.bdd.reorder({f"x{i}": 3 - i for i in range(4)})
        assert st.atoms((a & ~c) | b) == ("x", [9, 5])
    finally:
        conds.close()


def test_multiple_cases_per_target_and_ambiguous_edges():
    conds = structure.Conds()
    try:
        st = structure.Structurer(conds, place=int)
        a, b, c = (conds.sel("x", v) for v in (9, 5, 1))
        edges = [(3, a | b), (1, c), (2, ~(a | b | c))]
        st.g = SimpleNamespace(succ={0: edges})
        arms = [([9, 5], []), ([1], []), ([None], [])]
        assert st.arm_order(arms, [0] * 3) == [arms[1], arms[2], arms[0]]
        edges.append((4, b | c))
        assert st.arm_order(arms, [0] * 3) == arms
    finally:
        conds.close()


def structured(conds, succ, calls=(), limit=20, **kw):
    """The statements of the graph of ``succ`` (per node its successors, a branch's taken one
    first) in at most ``limit`` placements; nodes ``calls`` are tail calls."""
    g = structure.Graph(conds, count())
    for n, ts in enumerate(succ):
        g.add([("call" if n in calls else "s", n)] + [("return", [])] * (not ts))
    for n, ts in enumerate(succ):
        c = conds.var(("c", n)) if len(ts) > 1 else None
        g.succ[n] = [[t, k] for t, k in zip(ts, (c, c if c is None else ~c))]
    g.entry = 0
    g.remove(set(g.items) - set(g.dfs()[0]))
    st = structure.Structurer(conds, **kw)
    rounds, place = count(), st.place_all
    st.place_all = lambda: place() if next(rounds) < limit else pytest.fail("endless")
    return st.structure(g)


def tail_calls(items):
    """Whether ``items`` are a tail call."""
    return any(i[0] == "call" for i in items) and all(i[0] in ("call", "return") for i in items)


@pytest.mark.parametrize(
    "calls, succ",
    [
        ((2, 4), [[3, 2], [3, 2], [4], [2, 4], [2]]),
        ((1, 2), [[1, 3], [2], [1], [2, 1]]),
        ((1, 3), [[4, 1], [3], [4, 3], [1], [1, 2]]),
        ((4, 5), [[2, 4], [4, 2], [1, 3], [5], [5], [4]]),
    ],
)
def test_the_copies_of_tail_calls_end(calls, succ):
    """A cycle of tail calls entered at two of them is not unrolled for good."""
    conds = structure.Conds()
    try:
        out = repr(structured(conds, succ, calls, tail=tail_calls))
        assert all(f"('call', {n})" in out for n in calls)
    finally:
        conds.close()


def test_a_test_with_effects_left_nested_runs_them_once():
    """A test with effects whose own edge closes the loop of the test before it (2, then 1)
    stays nested where a condition of both would evaluate it out of turn: each block's
    statements are in the result once."""
    conds = structure.Conds()
    try:
        conds.var(("c", 1))
        out = repr(structured(conds, [[2], [2, 3], [3, 1], []], exprable=lambda items: True))
        assert [out.count(f"('s', {n})") for n in range(4)] == [1, 1, 1, 1]
    finally:
        conds.close()


def test_a_nested_tail_all_its_entries_copied_is_gone():
    """The tail around it is copied without it."""
    conds = structure.Conds()
    succ = [[1, 2], [2, 3], [3, 4], [4], [6, 5], [7, 6], [9, 8], [8], [9], []]
    try:
        kw = {"tail": tail_calls, "shared": lambda n: True, "falls": lambda p, y: y == p + 1}
        out = repr(structured(conds, succ, (3, 8), place=int, **kw))
        assert all(f"('call', {n})" in out for n in (3, 8))
    finally:
        conds.close()


def test_nested_tails_are_copied_outermost_first():
    """The nodes numbered against the control flow, no copy of a tail is copied again."""
    conds = structure.Conds()
    stages = 8
    last = 4 * stages
    ahead = [[4 * k + t for t in ts] for k in range(stages) for ts in ([1, 2], [3, 4], [3, 4], [4])]
    # Node 0 stays the entry; the others are numbered backwards.
    at = [0, *range(last, 0, -1)]
    succ = [None] * (last + 1)
    for n, ts in enumerate([*ahead, []]):
        succ[at[n]] = [at[t] for t in ts]
    try:
        out = structured(conds, succ, limit=60, shared=lambda n: True, place=int)
        assert repr(out).count("('s', ") < (last + 1) ** 2
    finally:
        conds.close()

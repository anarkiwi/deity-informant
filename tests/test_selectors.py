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
        g = structure.Graph(conds, count())
        for n in range(len(succ)):
            g.add([("call" if n in calls else "s", n)])
        for n, (t, *other) in enumerate(succ):
            c = conds.var(("c", n)) if other else None
            g.succ[n] = [[t, c], *([u, ~c] for u in other)]
        g.entry = 0
        g.remove(set(g.items) - set(g.dfs()[0]))
        st = structure.Structurer(conds, tail=lambda its: all(i[0] == "call" for i in its))
        rounds, place = count(), st.place_all
        st.place_all = lambda: place() if next(rounds) < 20 else pytest.fail("endless")
        out = repr(st.structure(g))
        assert all(f"('call', {n})" in out for n in calls)
    finally:
        conds.close()

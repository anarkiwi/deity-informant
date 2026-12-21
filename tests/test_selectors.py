"""Selector outcomes and arm ordering under mutually exclusive conditions."""

from types import SimpleNamespace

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

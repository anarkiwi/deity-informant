"""Dependence checks used by sidlifter.machineorder."""

from deity_informant.effects import Effects, propagate


def test_ordered_cells():
    load = Effects(reads=frozenset({1, 2}))
    write = Effects(writes=frozenset({2, 3}))
    assert load.independent(load)
    assert load.conflicts(write) == write.conflicts(load) == {2}
    assert not write.independent(write)
    assert not Effects(barrier=True).independent(load)


def test_reachable_facts_through_cycle():
    facts = {1: {"a"}, 2: {"b"}, 3: set()}
    assert propagate(facts, {1: [2], 2: [1, 3]}) == {i: {"a", "b"} for i in facts}

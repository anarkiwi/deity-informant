"""Managers of BDDs are freed after them, in whatever order a cycle is collected."""

import gc
import sys

from deity_informant.cgen import bdds


class Owner:
    def __init__(self):
        self.bdd = bdds.manager(self)


def owned():
    """What owns a manager, and the manager."""
    owner = Owner()
    return owner, owner.bdd


def held(bdd):
    """Whether ``bdd`` is held."""
    return any(one is bdd for _, one in bdds._HELD)  # pylint: disable=protected-access


def test_a_manager_outlives_the_bdds_collected_with_it(monkeypatch):
    said = []
    monkeypatch.setattr(sys, "unraisablehook", lambda what: said.append(str(what.exc_value)))
    owner, bdd = owned()
    bdd.declare("x")
    cycle = [bdd.var("x"), owner]
    cycle.append(cycle)
    one = id(bdd)
    del owner, bdd, cycle
    gc.collect()
    assert one in [id(bdd) for _, bdd in bdds._HELD]  # pylint: disable=protected-access
    bdds.release()
    assert not said and one not in [id(bdd) for _, bdd in bdds._HELD]


def test_a_manager_is_let_go_once_its_owner_has_and_no_bdd_is_left():
    owner, bdd = owned()
    bdds.release()
    assert held(bdd)
    true, owner.bdd = bdd.true, None
    bdds.release()
    assert held(bdd)
    del true
    bdds.release()
    assert not held(bdd)

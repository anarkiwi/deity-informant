"""BDD managers that outlive their BDDs.

A BDD reads its manager as it is released, and a cycle's objects are collected in any order: a
manager in one with its BDDs may be freed before them. Held here, it is in none."""

import weakref

from dd import cudd

#: ``[(the owner of a manager, the manager)]``.
_HELD = []


def manager(owner, **config):
    """A new manager for ``owner.bdd``, held until ``owner`` is gone or has let go of it and no
    BDD of it is left (:func:`release`)."""
    release()
    bdd = cudd.BDD()
    bdd.configure(**config)
    _HELD.append((weakref.ref(owner), bdd))
    return bdd


def release():
    """Let go of the managers nothing is left of."""
    for held in _HELD[:]:
        owner, bdd = held
        if getattr(owner(), "bdd", None) is not bdd and len(bdd) == 0 and held in _HELD:
            _HELD.remove(held)

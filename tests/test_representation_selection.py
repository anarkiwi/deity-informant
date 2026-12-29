"""Check component selection independently of identifier allocation."""

from types import SimpleNamespace

import pytest

from deity_informant.cgen import selection, viewplan


def _module():
    return SimpleNamespace(
        element_cells={},
        calls_do={},
        field_roles={},
        access_roles={
            10: {"feeds": ["selector"], "role": "selector"},
            11: {"feeds": ["predicate", "selector"], "role": "predicate_selector"},
            12: {"feeds": ["predicate", "selector"], "role": "predicate_selector"},
        },
        store_anchors={10: {10, 11}, 11: {11, 12}, 30: {30}},
        view_stores={a: [viewplan.Store((a,), a, "clear")] for a in [10, 11, 30]},
    )


def test_component():
    plans = selection.select(_module())
    selection.verify(plans)
    assert plans[11]["component"] == 10
    assert plans[10]["rule"] == plans[11]["rule"] == "update"
    assert plans[30]["component"] == 30
    plans[11]["rule"] = "access"
    with pytest.raises(ValueError, match="conflicting"):
        selection.verify(plans)


def test_counterfactual():
    mod = _module()
    mod.view_stores[30] = [viewplan.Store((10,), 30, None)]
    token = selection.enabled.set(frozenset())
    try:
        plans = selection.select(mod)
        assert all(plan["rule"] == "fallback" for plan in plans.values())
        assert plans[30]["component"] == 10
    finally:
        selection.enabled.reset(token)
    plans = selection.select(_module())
    plans[11]["stores"] = []
    with pytest.raises(ValueError, match="witness"):
        selection.verify(plans)


def test_layout():
    root = {"address": 10, "bytes": 3, "kind": "block", "runs": [[10, 11], [15, 17]]}
    objects = {
        "B": root,
        "x": {
            "address": 15,
            "kind": "object",
            "mutable": True,
            "backing": "B",
            "bytes": 2,
            "offset": 1,
        },
    }
    views = [{"anchor": 15, "targets": [15, 16]}]
    assert selection.emitted(objects, views) == {15: ("B", 1), 16: ("B", 2)}
    objects["x"]["offset"] = 0
    with pytest.raises(ValueError, match="offset"):
        selection.emitted(objects, views)

"""The decision ledger is independent of emitted C and reproducible offline."""

import json
from copy import deepcopy

import pytest

import test_cell_reach as reach
import test_certified as certified
import test_cgen as cgen_tests
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import inventory, planner

pytestmark = cgen_tests.pytestmark


def test_checkpoint(prefix, tmp_path, capsys):
    """Trace an operand alias through two init states and a saved checkpoint."""
    source = reach.patched_operand(["arg+1"])
    labels, _, control, baseline = reach.lifted(prefix, source)
    address = labels["arg"] + 1
    with planner.capture(explain_addresses=[address]) as results:
        _, image, c, info = reach.lifted(prefix, source)
    assert inventory.observer.get() is None and "inventory" not in baseline
    assert (c, info["headers"]) == (control, baseline["headers"])
    certified.plays(tmp_path, image, labels, c, info, 9)
    assert len(results) == 1
    checkpoint = results[0]
    assert len(checkpoint["storage"]) == 2
    rows = list(planner.explain(checkpoint, address=address))
    assert any(row["site"]["write"] and row["site"]["pc"] == labels["put"] for row in rows)
    assert any(b and "by" in b for row in rows for b in row["because"])
    assert any(row["origins"]["mlir"] for row in rows)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(checkpoint))
    capsys.readouterr()
    planner.main([str(path), "--address", hex(address)])
    assert list(map(json.loads, capsys.readouterr().out.splitlines())) == rows
    for key, field, value, reason in [
        ("decisions", "site", 9999, "coverage"),
        ("storage", "state", -10, "changed checkpoint"),
    ]:
        bad = deepcopy(checkpoint)
        bad[key][0][field] = value
        with pytest.raises(ValueError, match=reason):
            planner.verify(bad)
    bad = deepcopy(checkpoint)
    bad["storage"][0]["objects"][0]["backing"] = "absent"
    with pytest.raises(ValueError, match="backing"):
        planner.verify(bad)


def test_deterministic_checkpoint(prefix):
    """A pointer fetch and data read can share a PC without merging their targets."""
    source = reach.device_pointer("", "buf:    .byte 0,0,0,0,0,0")
    with planner.capture() as results:
        reach.lifted(prefix, source)
        reach.lifted(prefix, source)
    assert len(results) == 2
    first, second = results[0], results[1]
    assert first == second
    pointer = next(x for x in first["facts"]["sites"] if x["role"] == "pointer_low")
    rows = list(planner.explain(first, pc=pointer["pc"]))
    assert {x["site"]["role"] for x in rows} >= {"pointer_low", "pointer_high", "data"}
    assert len({x["site"]["slot"] for x in rows}) >= 3
    assert not list(planner.explain(first, name="not_a_real_variable"))

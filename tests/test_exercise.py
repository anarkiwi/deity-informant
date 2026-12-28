"""Certified inventory of a synthetic routine with grouped writes and a patched operand."""

from types import SimpleNamespace

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import harness, inventory
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases


@pytest.mark.usefixtures("prefix")
def test_inventory_of_checked_playroutine():
    case = next(c for c in cases() if c.name == "operand")
    report = exercise(case)
    assert not inventory.enabled.get()
    assert report["smc"]["scalars"] == 1 and not report["smc"]["unlifted"]
    assert {0xFB, 0xFC} <= set(report["ssa_scratch"])
    rows = list(report["layouts"][0]["storage"].values())
    assert all("multi_result" not in row.get("roles", []) for row in rows)
    assert all(not {0xFB, 0xFC}.intersection(row.get("scratch", [])) for row in rows)


@pytest.mark.usefixtures("prefix")
def test_grouped_registers():
    case = next(c for c in cases() if c.name == "reverse")
    report = exercise(case)
    assert {x["group"] for x in report["io"]} == {"SID_V_FREQ_LO"}


@pytest.mark.parametrize("partial", [True, False])
def test_incomplete_or_differing_replay_fails(monkeypatch, partial):
    case = next(cases())
    result = SimpleNamespace(
        calls=case.plays if partial else case.plays + 1,
        attributed=SimpleNamespace(differ=[(1, [0xD400])]),
    )
    monkeypatch.setattr(harness, "translate_and_replay", lambda *args, **kwargs: result)
    with pytest.raises(AssertionError, match="replayed" if partial else "difference"):
        exercise(case)

"""Phase timing for prepared program images."""

import types

import pytest

from deity_informant import NATIVE, profiling
from deity_informant.smc import asm, exercise
from deity_informant.smc.asm import hi
from deity_informant.smc.playroutine import cases


def test_clock_times_wrapped_functions_and_their_importers():
    original = asm.hi
    with profiling.Clock() as clock:
        clock.wrap("states", asm.__name__, "hi")
        clock.wrap("states", asm.__name__, "hi")
        clock.wrap("missing", "liftime_absent_module", "hi")
        clock.wrap("missing", asm.__name__, "absent")
        assert asm.hi(0x1234) == 0x12 and hi(0x5678) == 0x56
        got = clock.report()
        assert list(got) == ["states"] and got["states"]["n"] == 2
        clock.lifts = [{"a": 1, "b": 2}, {"a": 1, "b": 3}, None]
        assert clock.changed() == [["b"]]
    assert asm.hi is hi is original


def test_table_lists_phases_and_parts():
    results = {
        "t/detected": {"wall": 2.0, "certify": {"s": 1.5, "n": 1}, "times": {"lift": 0.5}},
        "u/none": {
            "wall": 1.0,
            "lift.wholeprog": {"s": 0.25, "n": 2},
            "native0": {"vsa": 0.2},
            "cost0": {"calls": 4096},
        },
    }
    text = profiling.table(results).splitlines()
    assert text[0] == "| phase | t/detected | u/none |"
    assert "| wall | 2.00 | 1.00 |" in text
    assert "| certify | 1.50 |  |" in text
    assert "| lift.wholeprog |  | 0.25 (2) |" in text
    assert "| times.lift | 0.50 |  |" in text and "| native0.vsa |  | 0.20 |" in text
    assert "| cost0.calls |  | 4096 |" in text


def test_cost_sums_each_states_counts():
    """A certification's counts are its states' cost records summed; none without records."""
    rec = {"calls": 3, "situations": 2, "compositions": 1, "restored": 0, "repeated": {"calls": 1}}
    facts = types.SimpleNamespace(certificates=[{"cost": rec}, {"cost": rec}, {}])
    assert profiling.cost_of(facts) == {
        "calls": 6,
        "situations": 4,
        "compositions": 2,
        "restored": 0,
        "repeated": 2,
        "states": 2,
    }
    assert not profiling.cost_of(types.SimpleNamespace(certificates=[{}]))
    assert not profiling.cost_of(object())


def test_plain_orders_mappings_and_sets():
    v = {"b": {2, 1}, "a": (frozenset({3}), [{"x": 1}])}
    assert profiling.plain(v) == [["a", [[3], [[["x", 1]]]]], ["b", [1, 2]]]


@pytest.mark.skipif(not NATIVE, reason="lift timing needs the native extension")
def test_profile_program():
    case = next(iter(cases()))
    with profiling.measure() as clock:
        result = exercise.exercise(case)
    report = clock.report()
    assert report["states"]["n"] == report["certify"]["n"] == 1
    assert report["lift.wholeprog"]["n"] == len(clock.native)
    assert clock.native[0]["emit"] >= 0
    assert clock.cost[0]["calls"] == case.plays
    assert dict(dict(clock.facts[0])["certificates"][0])["calls"] == case.plays
    assert clock.extents is not None
    assert result["metrics"]["certified_io_sites"] > 0

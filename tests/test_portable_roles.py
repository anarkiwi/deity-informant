"""Proven memory updates of checked synthetic state and instruction operand programs."""

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.smc.asm import assemble
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases
from deity_informant.smc.variations import variants


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize("case", list(variants(42))[:4], ids=lambda c: c.name)
def test_indexed_updates(case):
    _, labels = assemble(case.source, case.origin)
    report = exercise(case)
    rows = {x["role"]: x for x in report["movements"] if x["indexed"]}
    assert rows.keys() == {"counter", "flag", "latch", "sweep"}
    assert rows["flag"]["changes"] == [("flip", 1)]
    assert rows["counter"]["changes"] == [("step", 1)]
    assert rows["sweep"]["changes"] == [("rate", -1), ("rate", 1)]
    assert rows["latch"]["changes"][0][0] == "replace"
    width = 1 if case.name == "gated_index" else 4
    for name, row in rows.items():
        start = labels[name]
        assert row["targets"] == list(range(start, start + width))
        assert row["indexed"][0] == start
    if case.name == "roles_region":
        assert labels["temp"] in report["ssa_scratch"]
        assert "object/unknown/counter/shared/multi-address/read+write" in report["signatures"]


@pytest.mark.usefixtures("prefix")
def test_split_write_keeps_one_logical_object():
    case = next(c for c in variants(42) if c.name == "patch_object")
    _, labels = assemble(case.source, case.origin)
    report = exercise(case)
    start = labels["take"] + 1
    row = next(r for r in report["indexed_objects"] if r["address"] == start)
    assert row["addresses"] == [start, labels["spill"], labels["spill"] + 1]
    assert row["role_addresses"]["io_data"] == [start]
    assert row["role_addresses"]["computed_store"] == row["addresses"][1:]
    assert (
        "object/unknown/computed_store+io_data+latch/single/multi-address/write"
        in report["signatures"]
    )


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize("case", list(cases(42)), ids=lambda c: c.name)
def test_state_and_scratch(case):
    report = exercise(case)
    for key in ("raw_region_uses", "raw_io_sites", "unclassified_globals", "unclassified_fields"):
        assert report["metrics"][key] == 0
    if case.name == "operand":
        scratch = {0xFB, 0xFC}
        assert scratch <= set(report["ssa_scratch"])
        for obj in report["layouts"][0]["storage"].values():
            assert not scratch.intersection(obj.get("scratch", ()))
            assert "multi_result" not in obj.get("roles", ())
    if case.name == "reverse":
        assert {x["group"] for x in report["io"]} == {"SID_V_FREQ_LO"}
    if case.name in ("array", "offsets", "pointer"):
        assert "object/unknown/accumulator/single/multi-address/read+write" in report["signatures"]
    if case.name == "alias":
        # Equal target sets alone cannot equate a pointer and an array selector.
        assert all(x["role"] != "accumulator" for x in report["movements"])

"""Storage layouts reached by the state and patch variations."""

from dataclasses import replace

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.smc.exercise import exercise
from deity_informant.smc.storage_cases import (
    device_operand,
    routing,
    indexed_patch,
    opcode_dispatch,
)
from deity_informant.smc.variations import variants


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize("case", list(variants(42)), ids=lambda case: case.name)
def test_variations(case):
    report = exercise(case)
    assert report["metrics"]["unclassified_globals"] == 0
    if case.name == "patch_object":
        assert report["smc"]["scalars"] == 1 and not report["smc"]["unlifted"]
        assert "wr" not in report["helpers"]
        assert (
            "object/unknown/computed_store+io_data+latch/single/multi-address/write"
            in report["signatures"]
        )
    elif case.name == "patch_scalar":
        assert "scalar/unknown/io_data/single/fixed/write" in report["signatures"]
    elif case.name == "gated_index":
        assert "object/unknown/flag/single/fixed/read+write" in report["signatures"]
    else:
        kind = case.name.removeprefix("roles_")
        owner = "shared" if kind == "region" else "single"
        roles = (
            "counter+flag+latch+sweep"
            if kind == "region"
            else "counter+flag+io_data_store_data+latch+predicate_store_data+sweep"
        )
        assert f"{kind}/mixed/{roles}/{owner}/multi-address/read+write" in report["signatures"]


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize(
    "case", [*routing(), indexed_patch(), opcode_dispatch()], ids=lambda c: c.name
)
def test_routing(case):
    report = exercise(case)
    assert report["metrics"]["unclassified_globals"] == 0
    signatures = set(report["signatures"])
    if case.name.startswith("dispatch"):
        assert {
            "io/named",
            "modes/region/unknown/absy",
            "modes/region/unknown/abs+indy",
        } <= signatures
        assert "RAM" not in report["layouts"][0]["storage"]
    elif case.name == "indexed_patch":
        assert {
            "modes/scalar/unknown/abs+absx",
            "scalar/unknown/io_data/shared/multi-address/read+write",
        } <= signatures
    else:
        assert "scalar/unknown/indexed_store/single/fixed/write" in signatures
        assert not any(s.startswith("scalar/scratch/") for s in signatures)


@pytest.mark.usefixtures("prefix")
def test_device_operand():
    report = exercise(device_operand())
    assert report["smc"]["scalars"] == 1 and not report["smc"]["unlifted"]
    assert "wr" not in report["helpers"]
    assert report["metrics"]["raw_io_sites"] == 0


@pytest.mark.usefixtures("prefix")
def test_indexed_operand_and_data_readback():
    """Observe both spill bytes and the operand at a nonzero offset on replay."""
    case = next(c for c in variants(42) if c.name == "patch_object")
    source = case.source.replace(
        "STA take+1,X", "STA take,X\nLDA spill\nSTA $D402\nLDA spill+1\nSTA $D403"
    )
    source = source.replace(".byte 0,5,6,0", ".byte 1,6,7,1")
    report = exercise(replace(case, source=source))
    assert report["smc"]["scalars"] == 1 and not report["smc"]["unlifted"]
    assert report["metrics"]["io_sites"] == 4
    assert "wr" not in report["helpers"]

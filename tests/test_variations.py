"""Storage layouts reached by the state and patch variations."""

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.smc.exercise import exercise
from deity_informant.cgen.promotion import UnexpressedCell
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
    if case.name == "patch_object":
        assert "object/unknown/latch/single/multi-address/write" in report["signatures"]
    elif case.name == "patch_scalar":
        assert "scalar/unknown/unclassified/single/fixed/write" in report["signatures"]
    elif case.name == "gated_index":
        assert "object/unknown/flag/single/fixed/read+write" in report["signatures"]
    else:
        kind = case.name.removeprefix("roles_")
        owner = {"region": "shared", "block": "indirect-or-unused", "held": "single"}[kind]
        assert (
            f"{kind}/mixed/counter+flag+latch+sweep/{owner}/multi-address/read+write"
            in report["signatures"]
        )


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize(
    "case", [*routing(), indexed_patch(), opcode_dispatch()], ids=lambda c: c.name
)
def test_routing(case):
    report = exercise(case)
    signatures = set(report["signatures"])
    if case.name.startswith("dispatch"):
        assert {
            "io/named",
            "modes/region/unknown/absy",
            "runtime/unknown/unclassified/indirect-or-unused/no-sites/none",
        } <= signatures
    elif case.name == "indexed_patch":
        assert {
            "modes/scalar/unknown/abs+absx",
            "scalar/unknown/unclassified/shared/multi-address/read+write",
        } <= signatures
    else:
        assert "scalar/scratch/unclassified/indirect-or-unused/fixed/read+write" in signatures


@pytest.mark.usefixtures("prefix")
@pytest.mark.xfail(
    strict=True,
    raises=UnexpressedCell,
    reason="A shared indexed store to a device and an immediate loses the promoted cell",
)
def test_device_operand():
    report = exercise(device_operand())
    assert report["smc"]["unlifted"] == 0

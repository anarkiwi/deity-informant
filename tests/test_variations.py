"""Certified accesses of the state and patch variations."""

from dataclasses import replace

import pytest

from deity_informant.smc.exercise import exercise
from deity_informant.smc.storage_cases import (
    device_operand,
    routing,
    indexed_patch,
    opcode_dispatch,
)
from deity_informant.smc.variations import variants


@pytest.mark.parametrize("case", list(variants(42)), ids=lambda case: case.name)
def test_variations(case):
    report = exercise(case)
    if case.name.startswith("patch_"):
        assert report["metrics"]["smc_operands"] == 1
        signature = (
            "write/operand+ram/absx/multi-address"
            if case.name == "patch_object"
            else "write/operand/abs/fixed"
        )
        assert signature in report["signatures"]
    else:
        assert report["metrics"]["smc_operands"] == 0
        span = "fixed" if case.name == "gated_index" else "multi-address"
        assert f"write/ram/absx/{span}" in report["signatures"]


@pytest.mark.parametrize(
    "case", [*routing(), indexed_patch(), opcode_dispatch()], ids=lambda c: c.name
)
def test_routing(case):
    report = exercise(case)
    signatures = set(report["signatures"])
    if case.name.startswith("dispatch"):
        assert {"write/io+ram/indy/multi-address", "read/ram/absy/multi-address"} <= signatures
    elif case.name == "indexed_patch":
        assert "write/operand+ram/absx/multi-address" in signatures
        assert report["metrics"]["smc_operands"] == 3
    else:
        assert "smc/opcode" in signatures
        assert "write/io+ram/abs+absx/multi-address" in signatures


def test_device_operand():
    report = exercise(device_operand())
    assert report["metrics"]["smc_operands"] == 1
    assert "write/io+operand/absx/multi-address" in report["signatures"]


def test_indexed_operand_and_data_readback():
    """Observe both spill bytes and the operand at a nonzero offset on replay."""
    case = next(c for c in variants(42) if c.name == "patch_object")
    source = case.source.replace(
        "STA take+1,X", "STA take,X\nLDA spill\nSTA $D402\nLDA spill+1\nSTA $D403"
    )
    source = source.replace(".byte 0,5,6,0", ".byte 1,6,7,1")
    report = exercise(replace(case, source=source))
    assert report["metrics"]["smc_operands"] == 1
    assert report["metrics"]["io_sites"] == 4
    assert report["io_addresses"] == [0xD400, 0xD401, 0xD402, 0xD403]

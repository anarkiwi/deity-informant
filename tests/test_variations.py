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


def _classified(report):
    for key in (
        "unmirrored",
        "fragmented_words",
        "unresolved_table_reads",
        "indexed_accesses_without_storage_identity",
        "unclassified_computed_words",
        "unclassified_globals",
        "unclassified_fields",
        "raw_io_sites",
        "raw_region_uses",
    ):
        assert report["metrics"][key] == 0


@pytest.mark.parametrize("case", list(variants(42)), ids=lambda case: case.name)
def test_variations(case):
    report = exercise(case)
    counts = report["smc"]["promotion"]
    _classified(report)
    assert report["metrics"]["unlifted_smc_operands"] == counts["unlifted"] == 0
    assert counts["bytes"] == {}
    assert counts["scalars"] == int(case.name.startswith("patch_"))
    assert "wr" not in report["helpers"]
    if case.name.startswith("patch_"):
        assert report["metrics"]["smc_operands"] == 1
        signature = (
            "write/operand+ram/absx/multi-address"
            if case.name == "patch_object"
            else "write/operand/abs/fixed"
        )
        assert signature in report["signatures"]
        if case.name == "patch_object":
            assert {
                "region/unknown/computed_store+latch/single/multi-address/write",
                "scalar/unknown/io_data+latch/single/multi-address/write",
            } <= set(report["signatures"])
    else:
        assert report["metrics"]["smc_operands"] == 0
        if case.name == "gated_index":
            assert "object/unknown/flag/single/fixed/read+write" in report["signatures"]
        span = "fixed" if case.name == "gated_index" else "multi-address"
        assert f"write/ram/absx/{span}" in report["signatures"]


@pytest.mark.parametrize(
    "case", [*routing(), indexed_patch(), opcode_dispatch()], ids=lambda c: c.name
)
def test_routing(case):
    report = exercise(case)
    _classified(report)
    assert not report["metrics"]["unlifted_smc_operands"]
    signatures = set(report["signatures"])
    if case.name.startswith("dispatch"):
        assert {
            "io/named",
            "modes/region/unknown/abs+indy",
            "write/io+ram/indy/multi-address",
            "read/ram/absy/multi-address",
        } <= signatures
        assert "RAM" not in report["layouts"][0]["storage"]
    elif case.name == "indexed_patch":
        assert "write/operand+ram/absx/multi-address" in signatures
        assert report["metrics"]["smc_operands"] == 3
        assert report["smc"]["promotion"] == {
            "scalars": 1,
            "fields": 0,
            "unread": 2,
            "bytes": {},
            "unlifted": 0,
        }
        assert {
            "modes/scalar/unknown/abs+absx",
            "scalar/unknown/io_data/shared/multi-address/read+write",
        } <= signatures
    else:
        assert report["smc"]["promotion"]["scalars"] == 2
        assert not report["metrics"]["raw_io_sites"]
        assert "scalar/unknown/indexed_store/single/fixed/write" in signatures
        assert not any(s.startswith("scalar/scratch/") for s in signatures)
        assert "smc/opcode" in signatures
        assert "write/io+ram/abs+absx/multi-address" in signatures


def _exercise_scalar(case):
    report = exercise(case)
    assert report["metrics"]["smc_operands"] == 1
    assert report["smc"]["promotion"]["scalars"] == 1
    assert not report["metrics"]["unlifted_smc_operands"]
    _classified(report)
    return report


def test_device_operand():
    report = _exercise_scalar(device_operand())
    assert "wr" not in report["helpers"]
    assert "write/io+operand/absx/multi-address" in report["signatures"]


def test_indexed_operand_and_data_readback():
    """Observe both spill bytes and the operand at a nonzero offset on replay."""
    case = next(c for c in variants(42) if c.name == "patch_object")
    source = case.source.replace(
        "STA take+1,X", "STA take,X\nLDA spill\nSTA $D402\nLDA spill+1\nSTA $D403"
    )
    source = source.replace(".byte 0,5,6,0", ".byte 1,6,7,1")
    report = _exercise_scalar(replace(case, source=source))
    assert "wr" not in report["helpers"]
    assert report["metrics"]["io_sites"] == 4
    assert report["io_addresses"] == [0xD400, 0xD401, 0xD402, 0xD403]


def test_mixed_device_operand_and_data():
    """Route writes to an operand, data and a device through a single instruction."""
    case = device_operand()
    source = (
        case.source.replace("AND #1", "AND #3")
        .replace("JSR emit\nJSR emit", "LDA spill\nSTA $D406\nJSR emit\nJSR emit")
        .replace(
            "offsets: .byte 0,lo($D400-(patch+1))",
            """spill: .byte 0
offsets: .byte 0,lo($D400-(patch+1)),lo(spill-(patch+1)),0""",
        )
    )
    report = _exercise_scalar(replace(case, source=source))
    assert "write/io+operand+ram/absx/multi-address" in report["signatures"]


def test_indexed_patch_both_address_bytes():
    case = replace(
        indexed_patch(),
        source="""init: RTS
play: INC tick
LDA tick
AND #1
TAX
JSR emit
LDA tick
STA patch+1,X
JSR emit
RTS
emit: LDA patch+1
patch: LDA $3000
STA $D415
RTS
tick: .byte 0
end:
""",
        plays=16,
        origin=4096,
    )
    report = exercise(case)
    _classified(report)
    assert report["smc"]["promotion"]["scalars"] == 2
    assert report["metrics"]["unlifted_smc_operands"] == 0


def test_operand_read_as_table_data():
    """Read the patched immediate through both instruction fetch and indexed data access."""
    case = next(c for c in variants(42) if c.name == "patch_object")
    source = case.source.replace("STA take+1,X", "STA take+1\nLDA take+1,X\nSTA $D402").replace(
        "spill: .byte 0,0", "spill: .byte 42,77"
    )
    report = _exercise_scalar(replace(case, source=source))
    assert "read/operand+ram/absx/multi-address" in report["signatures"]
    assert report["io_addresses"] == [0xD400, 0xD401, 0xD402]

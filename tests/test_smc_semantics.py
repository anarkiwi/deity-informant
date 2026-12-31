"""Check semantic scorecard populations against executable decisions."""

from types import SimpleNamespace

from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_portable_arrays import SHARED
from test_portable_inventory import fixture_audit  # noqa: F401  pylint: disable=unused-import
from test_portable_storage import LANES

from deity_informant.cgen import mlir, portable_roles
from deity_informant.smc.exercise import exercise
from deity_informant.smc.semantics import _storage, analyze
from deity_informant.smc.variations import variants


def test_parallel_fields(audit):
    _, report = audit(LANES)
    counts = analyze(report)
    assert counts["strided_array_accesses"] == 4
    assert counts["sparse_array_accesses"] == 4
    assert counts["array_candidates"] == counts["array_views_recovered"] == 5
    assert counts["record_groups_considered"] == counts["record_groups_recoverable"] == 1
    assert counts["record_fields_recoverable"] == 2

    fields = [r for r in report["semantic"]["tables"] if "indices" in r["storage"]]
    fields[0]["recovered"] = False
    missed = analyze(report)
    assert missed["array_candidates"] == 5 and missed["array_views_recovered"] == 4
    assert missed["record_groups_recoverable"] == 0


def test_overlapping_indices_are_not_parallel(audit):
    _, report = audit(SHARED)
    counts = analyze(report)
    assert counts["record_groups_considered"] == 1
    assert counts["record_groups_recoverable"] == 0


def test_update_and_pointer_evidence(prefix):
    case = next(c for c in variants(42) if c.name == "roles_held")
    report = exercise(case)
    counts = analyze(report)
    assert counts["movement_candidates"] == 5
    assert counts["movement_sweep"] == counts["movement_cursor"] == counts["movement_flag"] == 1
    assert counts["movement_counter"] == counts["movement_latch"] == 1
    assert counts["indexed_objects"] == 4
    assert counts["paired_words"] == counts["paired_table_accesses"] == 1
    assert counts["indirect_views_recovered"] == counts["indirect_data_accesses"] == 1
    assert counts["io_group_sites"] == 7
    assert counts["position_reads_without_step"] == 1

    for row in report["semantic"]["tables"]:
        if row["kind"] == "table":
            row["recovered"] = False
    assert analyze(report)["indirect_views_recovered"] == 0


def test_operand_consumers(prefix):
    case = next(c for c in variants(42) if c.name == "patch_object")
    counts = analyze(exercise(case))
    assert counts["scalar_smc_operands"] == counts["readable_smc_operands"] == 1
    assert counts["smc_sink_io_data"] == 1
    assert counts["smc_sink_predicate"] == counts["smc_operands_without_sink"] == 0


def test_physical_byte_populations():
    storage = {
        "root": {"kind": "struct"},
        "member": {
            "kind": "field",
            "mutable": True,
            "bytes": 4,
            "scratch": [11],
            "role_addresses": {"counter": [11, 12], "selector": [12]},
            "padding": [(13, 13)],
        },
        "window": {
            "kind": "region",
            "mutable": False,
            "address": 20,
            "bytes": 5,
            "runs": [(20, 23)],
            "padding": [(21, 21)],
        },
        "lane": {
            "kind": "region",
            "mutable": False,
            "address": 20,
            "bytes": 3,
            "addresses": [20, 21, 24],
        },
    }
    counts = _storage({"ssa_scratch": [10, 11], "layouts": [{"storage": storage}]})
    assert counts["scratch_bytes"] == 2 and counts["ssa_scratch_bytes"] == 1
    assert counts["nonscratch_bytes"] == 2 and counts["classified_nonscratch_bytes"] == 1
    assert counts["immutable_bytes"] == 8 and counts["padding_bytes"] == 4
    assert counts["duplicate_immutable_bytes"] == 1


def test_store_only_operand(audit):
    _, report = audit(LANES)
    write = mlir.Op("memref.store", [], ["%x", "%m", "%i"], "", [])
    read = mlir.Op("memref.load", ["%v"], ["%m", "%j"], "", [])
    shared = SimpleNamespace(name="patched")
    mod = SimpleNamespace(
        storage={write: shared, read: SimpleNamespace(name="other")},
        scalar_accesses={},
        scalars={"patched": 11, "other": 13},
        fields={},
    )
    accesses = {"play": [(write, (11,)), (read, ())]}
    operands = {11: [], 13: []}
    report["operand_sinks"] = operands
    report["store_only_operands"] = portable_roles.store_only(mod, operands, accesses)
    assert report["store_only_operands"] == [11]
    counts = analyze(report)
    assert counts["smc_operands_without_sink"] == 2
    assert counts["smc_store_only_operands"] == counts["smc_unexplained_operands"] == 1
    mod.scalar_accesses[read] = (shared,)
    assert not portable_roles.store_only(mod, operands, accesses)
    del report["store_only_operands"]
    assert "smc_unexplained_operands" not in analyze(report)

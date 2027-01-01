"""Compiled and certified measurements for synthetic replays."""

from dataclasses import replace

import pytest

from deity_informant.cgen import inventory, mlir
from deity_informant.cgen.portable import Storage

from deity_informant.smc.exercise import exercise
from deity_informant.smc.metrics import recovery
from deity_informant.smc.playroutine import cases


def test_replay_cost():
    case = next(cases())
    first, second = [exercise(replace(case, plays=n))["metrics"] for n in (16, 32)]
    assert first["plays"] == 16 and second["plays"] == 32
    assert second["text_bytes"] == first["text_bytes"] > 0
    assert second["block_visits"] > first["block_visits"] >= 17
    assert first["io_sites"] > 0
    assert first["memory_bytes"] >= first["memory_regions"] >= 1


def test_play_timing():
    metrics = exercise(next(cases()), timed=True)["metrics"]
    assert metrics["cpu_ns"] > 0


def test_physical_coverage():
    row = {
        "mutable": True,
        "backing": "R",
        "roles": ["a", "b"],
        "role_addresses": {"a": [1, 2], "b": [2]},
    }
    unknown = {"mutable": True, "backing": "B", "roles": []}
    layout = {
        "storage": {
            "R": row,
            "alias": dict(unknown, kind="field", backing="R"),
            "B": unknown,
            "view": unknown,
        },
        "mutable_globals": 2,
        "mutable_bytes": 4,
    }
    report = {
        "layouts": [layout],
        "semantic": {
            "position_reads": [{"recovered": True}, {"recovered": False}],
            "words": [{"recovered": True}, {"recovered": False}],
            "cursors": [{"recovered": False}],
            "tables": [{"recovered": True}],
            "folded_table_reads": [{"value": 255, "recovered": True}],
        },
        "smc": {"unlifted": 3},
        "region_uses": [{"raw": True}, {"raw": False}],
        "io": [{"form": "group"}, {"form": "raw"}],
    }
    assert recovery(report) == {
        "position_reads": 2,
        "cursor_steps": 1,
        "words_considered": 2,
        "words_recovered": 1,
        "fragmented_words": 1,
        "unpaired_computed_words": 0,
        "arithmetic_words": 0,
        "repeated_byte_words": 0,
        "unclassified_computed_words": 0,
        "packed_bits_words": 0,
        "added_high_words": 0,
        "constant_bytes_words": 0,
        "state_low_words": 0,
        "state_high_words": 0,
        "fixed_low_words": 0,
        "fixed_high_words": 0,
        "shifted_high_words": 0,
        "selected_low_words": 0,
        "state_bytes_words": 0,
        "selected_high_words": 0,
        "loaded_or_updated_words": 0,
        "indexed_bytes_words": 0,
        "store_accesses": 0,
        "cell_accesses": 0,
        "shared_accesses": 0,
        "object_accesses": 0,
        "logical_state_arrays": 0,
        "lookup_accesses": 0,
        "logical_lookup_arrays": 0,
        "sparse_lookup_accesses": 0,
        "mutable_indexed_accesses": 0,
        "indexed_accesses_without_storage_identity": 0,
        "cursors_considered": 1,
        "cursors_recovered": 0,
        "unresolved_cursors": 1,
        "tables_considered": 1,
        "folded_table_reads": 1,
        "tables_recovered": 1,
        "unresolved_table_reads": 0,
        "indexed_accesses_without_table_identity": 0,
        "mutable_globals": 2,
        "mutable_bytes": 4,
        "classified_bytes": 2,
        "unclassified_globals": 1,
        "unclassified_fields": 1,
        "unlifted_smc_operands": 3,
        "io_sites": 2,
        "raw_io_sites": 1,
        "raw_region_uses": 1,
        "raw_region_rejected_unmarked": 1,
    }


def test_recovered_sites_without_paired_origins():
    report = {
        "layouts": [{"storage": {}, "mutable_globals": 0, "mutable_bytes": 0}],
        "region_uses": [],
        "smc": {"unlifted": 0},
        "io": [],
        "semantic": {
            "position_reads": [{"recovered": True}, {"recovered": False}],
            "cursors": [],
            "words": [
                {"recovered": True, "computed": False},
                {"recovered": True, "computed": True},
                {"recovered": False, "computed": False},
            ],
            "tables": [
                {"recovered": True, "kind": kind}
                for kind in ("table", "computed", "fixed", "displaced", "relocated", "page")
            ]
            + [{"recovered": False, "kind": None}],
        },
    }
    counts = recovery(report)
    assert counts["unpaired_computed_words"] == 1
    assert counts["words_recovered"] == 2 and counts["fragmented_words"] == 1
    assert counts["indexed_accesses_without_table_identity"] == 5
    assert counts["tables_recovered"] == 6 and counts["unresolved_table_reads"] == 1
    assert counts["unclassified_computed_words"] == 1
    decisions = report["semantic"]
    decisions["words"].extend(
        {"recovered": True, "computed": True, "composition": kind}
        for kind in ("repeated", "arithmetic")
    )
    for region in ("R", "R", "S"):
        decisions["tables"].append(
            {"recovered": True, "kind": "fixed", "storage": {"region": region, "offset": 2}}
        )
    counts = recovery(report)
    assert counts["unpaired_computed_words"] == 3
    assert counts["repeated_byte_words"] == counts["arithmetic_words"] == 1
    assert counts["logical_state_arrays"] == 2 and counts["mutable_indexed_accesses"] == 3
    assert counts["indexed_accesses_without_table_identity"] == 8
    assert counts["indexed_accesses_without_storage_identity"] == 5

    decisions["tables"].extend(
        {
            "recovered": True,
            "kind": "fixed",
            "storage": {"kind": "lookup", "region": "C", "offset": offset, **extra},
        }
        for offset, extra in ((2, {}), (2, {}), (8, {"indices": [0, 2]}))
    )
    counts = recovery(report)
    assert counts["lookup_accesses"] == 3 and counts["logical_lookup_arrays"] == 2
    assert counts["sparse_lookup_accesses"] == 1 and counts["mutable_indexed_accesses"] == 3
    assert counts["indexed_accesses_without_table_identity"] == 11
    assert counts["indexed_accesses_without_storage_identity"] == 5

    decisions["words"].extend(
        {"recovered": True, "computed": True, "composition": kind}
        for kind in ("added_high", "indexed_bytes", "unsupported")
    )
    decisions["tables"].extend(
        {"recovered": True, "kind": "fixed", "storage": {"kind": kind, "indices": [1, 3]}}
        for kind in ("shared", "cell", "store", "object", "unsupported")
    )
    counts = recovery(report)
    assert counts["added_high_words"] == counts["indexed_bytes_words"] == 1
    assert counts["unclassified_computed_words"] == 2
    assert counts["indexed_accesses_without_storage_identity"] == 6
    assert counts["sparse_lookup_accesses"] == 1
    assert counts["shared_accesses"] == counts["cell_accesses"] == 1
    assert counts["store_accesses"] == counts["object_accesses"] == 1


def test_overlap_requires_shared_state():
    store = mlir.Op("memref.store", [], [], "", [], pc=0x1200)
    read = mlir.Op("memref.load", [], [], "", [], pc=0x1234)
    one = Storage("one", 1, 6, True)
    other = Storage("other", 3, 6, False)
    memory = {store: one, read: other}
    runs = {store: [(1, 3), (5, 7)], read: [(3, 5)]}
    assert not inventory.unmirrored(memory, runs)
    runs[read] = [(3, 6)]
    assert inventory.unmirrored(memory, runs) == [0x1200]
    memory[read] = one
    assert not inventory.unmirrored(memory, runs)
    runs[read] = [(3, 4)]
    scalar = Storage("patch", 3, 3, True)
    split = {store: (scalar,)}
    assert inventory.unmirrored(memory, runs, split) == [0x1200]
    memory[read] = scalar
    assert not inventory.unmirrored(memory, runs, split)


def test_missing_semantic_evidence_fails():
    with pytest.raises(KeyError, match="semantic"):
        recovery({"layouts": [{"storage": {}}], "region_uses": []})

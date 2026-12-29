"""Compiled and semantic measurements for synthetic replays."""

from dataclasses import replace

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.smc.exercise import exercise
from deity_informant.smc.metrics import recovery
from deity_informant.smc.playroutine import cases


@pytest.mark.usefixtures("prefix")
def test_replay_cost():
    case = next(cases())
    first, second = [exercise(replace(case, plays=n))["metrics"] for n in (16, 32)]
    assert first["plays"] == 16 and second["plays"] == 32
    assert second["text_bytes"] == first["text_bytes"] > 0
    assert second["block_visits"] > first["block_visits"] >= 17
    assert first["io_sites"] > 0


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
            "words": [{"recovered": True}, {"recovered": False}],
            "cursors": [{"recovered": False}],
            "tables": [{"recovered": True}],
        },
        "smc": {"unlifted": 3},
        "region_uses": [{"raw": True}, {"raw": False}],
        "io": [{"form": "group"}, {"form": "raw"}],
    }
    assert recovery(report) == {
        "words_considered": 2,
        "words_recovered": 1,
        "fragmented_words": 1,
        "cursors_considered": 1,
        "cursors_recovered": 0,
        "unresolved_cursors": 1,
        "tables_considered": 1,
        "tables_recovered": 1,
        "unresolved_table_reads": 0,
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

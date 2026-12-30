"""Regression probes for the analysis handoff."""

import json

import pytest

import compare_ranges
from deity_informant import NATIVE


@pytest.mark.skipif(not NATIVE, reason="requires native lift")
def test_range_projection(capsys):
    compare_ranges.main(["--repeats", "1"])
    rows = json.loads(capsys.readouterr().out)
    expected = {
        "mask": list(range(8)),
        "stride": list(range(0, 16, 2)),
        "branch": list(range(7)),
        "hole": [x for x in range(128) if x != 21],
        "small_hole": [x for x in range(64) if x != 21],
        "call": list(range(4)),
        "stack": list(range(4)),
        "table": [2, 7, 11],
        "correlated": [0],
        "loop": [0, 2, 4, 6],
    }
    assert {k: row["sets"]["observed"] for k, row in rows.items()} == expected
    assert rows["hole"]["sets"]["ranges"] == expected["hole"]
    assert rows["table"]["sets"]["di"] == expected["table"]
    assert rows["table"]["sets"]["with_data"] == expected["table"]


def test_invalid_repetitions():
    with pytest.raises(SystemExit):
        compare_ranges.main(["--repeats", "0"])

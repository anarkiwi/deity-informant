"""Regression corpus selection."""

import json

import pytest

from deity_informant.smc import corpus


def test_select_and_replay(tmp_path, monkeypatch):
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"evidence": {"signatures": ["first", "absent"]}}))
    out = tmp_path / "suite.json"

    def observe(case):
        if case.name == "array":
            raise ValueError("assembly")
        return {"signatures": ["first" if case.name == "timer" else "second"]}

    monkeypatch.setattr(corpus, "exercise", observe)
    assert (
        corpus.main(["--workers", "1", "--target", str(target), "--out", str(out), "--rounds", "2"])
        == 1
    )
    saved = json.loads(out.read_text())
    assert saved["attempted"] == 10
    assert saved["matched"] == ["first"] and saved["missing"] == ["absent"]
    assert [x["case"]["name"] for x in saved["retained"]] == ["timer", "offsets"]
    assert saved["failed"][0]["case"]["name"] == "array"
    monkeypatch.setattr(corpus, "exercise", lambda case: {"signatures": ["second"]})
    replay = tmp_path / "replay.json"
    assert corpus.main(["--workers", "1", "--replay", str(out), "--out", str(replay)]) == 1
    result = json.loads(replay.read_text())
    assert result["attempted"] == 3
    assert result["failed"][0]["missing"] == ["first"]


def test_old_printer_signatures_are_incompatible(tmp_path):
    old = tmp_path / "suite.json"
    old.write_text(json.dumps({"schema": 2}))
    with pytest.raises(ValueError, match="machine access corpus"):
        corpus.main(["--replay", str(old), "--out", str(tmp_path / "out.json")])


def test_parallel_replay_keeps_failures_and_order(tmp_path):
    first, second, *_ = corpus.cases()
    broken = corpus.Case("invalid", "RTS", (), 1)
    path = tmp_path / "old.json"
    path.write_text(
        json.dumps(
            {
                "schema": 3,
                "matched": [],
                "missing": [],
                "retained": [],
                "failed": [{"case": vars(c), "error": "retry"} for c in (second, broken, first)],
            }
        )
    )
    out = tmp_path / "checked.json"
    assert corpus.main(["--replay", str(path), "--workers", "2", "--out", str(out)]) == 1
    result = json.loads(out.read_text())
    assert [row["name"] for row in result["history"]] == ["array", "invalid", "timer"]
    assert [row["case"]["name"] for row in result["failed"]] == ["invalid"]
    assert result["history"][0]["source_bytes"] and result["history"][2]["source_bytes"]

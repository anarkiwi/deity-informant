"""Corpus-guided pass ordering and independent validation."""

import json

import pytest

from test_unused import fixture_tools  # noqa: F401  pylint: disable=unused-import
from llvm_irbridge import MLIR, record

from deity_informant.cgen import dataset, experiment, schedule, study


def _record(tools, directory, source):
    with record(directory):
        tools.read(source, MLIR.module("cse", "canonicalize", "cse"))
    return next(dataset.rows([directory]))


@pytest.fixture(name="samples")
def fixture_samples(tools, tmp_path):
    return [
        _record(tools, tmp_path / "empty", "module { func.func @nothing() { return } }"),
        _record(
            tools,
            tmp_path / "add",
            """module {
          func.func @plus(%a: i8) -> i8 {
            %z = arith.constant 0 : i8
            %s = arith.addi %a, %z : i8
            return %s : i8
          }
        }""",
        ),
        _record(
            tools,
            tmp_path / "double",
            """module {
          func.func @repeat(%a: i8) -> (i8, i8) {
            %x = arith.addi %a, %a : i8
            %y = arith.addi %a, %a : i8
            return %x, %y : i8, i8
          }
        }""",
        ),
    ]


def test_counterexamples_and_holdout(samples, tmp_path):
    path = tmp_path / "data.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in samples))
    out = tmp_path / "report.json"
    assert schedule.main([str(path), "--out", str(out), "--budget", "60"]) == 0
    report = json.loads(out.read_text())
    assert report["status"] == "matched" and report["cache_hits"]
    assert report["witnesses"][0] == "empty"
    assert report["counterexamples"][0]["passes"] == []
    assert 0 < len(report["candidate"]) < len(report["production"])
    held = schedule.search(samples, 60, ["add", "double"])
    assert held["candidate"] == () and held["status"] == "rejected"
    assert set(held["failed_holdout"]) == {"add", "double"}
    reduced = schedule.search(samples, 60, reduce=True)
    assert reduced["status"] == "matched"
    assert reduced["candidate"] == ("canonicalize", "cse")
    limited = schedule.search(samples, 1)
    assert limited["status"] == "budget_exhausted" and "candidate" not in limited


def test_invalid_samples(samples, tmp_path):
    with pytest.raises(ValueError, match="duplicate"):
        schedule.search([*samples, samples[0]], 10)
    with pytest.raises(ValueError, match="holdouts"):
        schedule.search(samples, 10, ["missing"])
    (tmp_path / "empty/0/input").write_text("module {}")
    with pytest.raises(ValueError, match="changed snapshot"):
        schedule.search(samples, 10)


def test_protected_study(samples, tmp_path):
    path = tmp_path / "data.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in samples))
    out = tmp_path / "report.json"
    assert schedule.main([str(path), "--out", str(out), "--budget", "60"]) == 0
    root = tmp_path / "study"
    study.main([str(path), str(out), str(root)])
    result = json.loads((root / "summary.json").read_text())
    assert result["spent"] >= 2
    assert result["nominations"] == ["candidate"]
    assert (root / "ledger.sqlite").stat().st_size


@pytest.mark.usefixtures("tools")
def test_replay_study(tmp_path):
    directory = tmp_path / "timer"
    experiment.main(["capture", "timer", str(directory)])
    row = next(dataset.rows([directory]))
    path = tmp_path / "data.jsonl"
    path.write_text(json.dumps(row) + "\n")
    out = tmp_path / "report.json"
    assert schedule.main([str(path), "--out", str(out), "--budget", "100", "--reduce"]) == 0
    root = tmp_path / "study"
    study.main(
        [str(path), str(out), str(root), "--replay", "--omit-groups", "--sequence", "unknown-pass"]
    )
    arms = json.loads((root / "measurements.jsonl").read_text())["arms"]
    result = json.loads((root / "result.json").read_text())
    assert len(result["pipelines"]) == len(arms)
    assert any("timer" in reason for reason in result["failures"].values())
    assert "unpromoted cells" in arms["without-promote"]["error"]
    assert arms["without-propagate"]["verified"] == 1
    assert arms["production"]["cpu_ns"] > 0
    assert arms["production"]["plays"] == row["metrics"]["plays"]
    assert arms["candidate"]["verified"] == 1
    assert arms["candidate"]["block_visits"] == arms["production"]["block_visits"]
    assert arms["sequence-0"]["verified"] == 0 and "error" in arms["sequence-0"]
    assert "sequence-0" not in json.loads((root / "summary.json").read_text())["nominations"]


def test_replay_protection(samples, tmp_path, tools):
    row = samples[1]
    row["metrics"] = {"plays": 1}
    report = schedule.search([row], 60)
    stage = tmp_path / "add/0"

    def replay(_row):
        result = tools.read(
            (stage / "input").read_text(), MLIR.module("cse", "canonicalize", "cse")
        )
        return dict(
            dict.fromkeys(study.RECOVERY, 0),
            plays=1,
            memory_bytes=int(any(op.name == "arith.addi" for op in result.walk())),
        )

    root = tmp_path / "study"
    summary = study.compare([row], report, root, replay=replay, sequences=["cse"])
    assert "candidate" in summary["nominations"]
    assert "sequence-0" not in summary["nominations"]
    row["metrics"]["plays"] = 2
    with pytest.raises(ValueError, match="play count"):
        study.compare([row], report, tmp_path / "drift", replay=replay)


def test_named_sequence(samples, tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in samples))
    root = tmp_path / "study"
    study.main([str(path), str(root), "--sequence", "canonicalize,cse", "--sequence", "cse"])
    view = json.loads((root / "summary.json").read_text())
    assert view["nominations"] == ["sequence-0"]
    assert view["regressions"]["sequence-1"] == {"add": ["identical"]}


@pytest.mark.usefixtures("tools")
def test_automatic_study(tmp_path):
    directory = tmp_path / "timer"
    experiment.main(["capture", "timer", str(directory)])
    row = next(dataset.rows([directory]))
    path = tmp_path / "data.jsonl"
    path.write_text(json.dumps(row) + "\n")
    root = tmp_path / "study"
    study.main([str(path), str(root), "--budget", "300", "--group-depth", "3", "--explain"])
    report = json.loads((root / "search.json").read_text())
    assert report["status"] == "matched" and report["probes"]
    assert json.loads((root / "summary.json").read_text())["recommended"] == ["candidate"]
    explore = tmp_path / "explore"
    study.main(
        [
            str(path),
            str(explore),
            "--budget",
            "30",
            "--group-depth",
            "1",
            "--explore",
            "2",
            "--replay",
        ]
    )
    alternatives = json.loads((explore / "search.json").read_text())["proposals"]
    assert len(alternatives) == 2 and not alternatives[0]
    measurements = json.loads((explore / "measurements.jsonl").read_text())["arms"]
    assert "proposal-0" in measurements and "proposal-1" in measurements

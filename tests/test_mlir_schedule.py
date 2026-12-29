"""Corpus-guided pass ordering and independent validation."""

import json

import pytest

from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import dataset, experiment, mlir, schedule, study


def _record(prefix, directory, source):
    with experiment.capture(directory):
        mlir.run(prefix, ["mlir-opt", "--cse", "--canonicalize", "--cse", *mlir.PRINT], source)
    return next(dataset.rows([directory]))


@pytest.fixture(name="samples")
def fixture_samples(prefix, tmp_path):
    return [
        _record(prefix, tmp_path / "empty", "module { func.func @nothing() { return } }"),
        _record(
            prefix,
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
            prefix,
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
    assert reduced["candidate"] == ("--canonicalize", "--cse")
    limited = schedule.search(samples, 1)
    assert limited["status"] == "budget_exhausted" and "candidate" not in limited


def test_invalid_samples(samples, tmp_path):
    with pytest.raises(ValueError, match="duplicate"):
        schedule.search([*samples, samples[0]], 10)
    with pytest.raises(ValueError, match="holdouts"):
        schedule.search(samples, 10, ["missing"])
    (tmp_path / "empty/0/input.mlir").write_text("module {}")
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
    assert (root / "study.sqlite").stat().st_size

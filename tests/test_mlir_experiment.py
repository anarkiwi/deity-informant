"""Offline pass isolation and guarded replay of the original translation."""

import json
from dataclasses import replace

import pytest
from llvm_irbridge import MLIR, PRINT, Pipeline, record, substitute

from test_unused import fixture_tools  # noqa: F401  pylint: disable=unused-import
from lab import experiment

from deity_informant.cgen import mlir

SOURCE = """module {
  func.func @read(%x: i8) -> i8 {
    %z = arith.constant 0 : i8
    %v = arith.addi %x, %z : i8 loc("0x1000")
    return %v : i8
  }
}
"""


def test_omitted_pass_and_source_location(tools, tmp_path):
    tidy = MLIR.module("canonicalize", "cse")
    with record(tmp_path):
        expected = mlir.generic(tools.read(SOURCE, tidy, op_type=mlir.Op.read))
    (stage,) = experiment.stages(tmp_path)
    assert stage.path == tmp_path / "0" and stage.passes == tidy.steps
    assert mlir.generic(mlir.parse(stage.text("baseline"))) == expected
    rows = experiment.compare(stage.path, tmp_path / "out", omit=True, pc=0x1000)
    assert rows[1]["sites"] == {"0x1000 arith.addi": 1}
    assert rows[2]["identical"]
    kept = Pipeline.parse("mlir-opt", rows[1]["pipeline"])
    with substitute(stage.path, kept) as observed:
        names = [op.name for op in tools.read(SOURCE, tidy, op_type=mlir.Op.read).walk()]
    assert "arith.addi" in names and "arith.addi" in observed["output"]
    with pytest.raises(ValueError, match="record again"), substitute(stage.path, kept):
        tools.read(SOURCE + "\n", tidy)
    with pytest.raises(ValueError, match="expected flat"):
        _ = replace(stage, pipeline=MLIR.module(MLIR.function("cse"))).passes
    assert tools.read(SOURCE, tidy).regions[0][0].ops[0].regions[0][0].ops[0].name == "func.return"


def test_other_calls_are_not_stages(tools, tmp_path):
    with record(tmp_path):
        tools.stream([("mlir-opt", *PRINT)], SOURCE)
        tools.read(SOURCE, MLIR.module("cse"))
    assert [stage.path.name for stage in experiment.stages(tmp_path)] == ["1"]
    with pytest.raises(ValueError, match="recorded mlir-opt pipeline"):
        experiment.compare(tmp_path / "0", tmp_path / "out")


@pytest.mark.usefixtures("tools")
def test_checked_pipeline_replay(tmp_path, capsys):
    experiment.main(["capture", "timer", str(tmp_path)])
    stage = tmp_path / "0"
    out = tmp_path / "out"
    trace = experiment.compare(stage, out)
    assert trace[-1]["identical"]
    assert trace[0]["ops"]["memref.load"] > trace[-1]["ops"]["memref.load"]
    passes = ",".join(Pipeline.parse("mlir-opt", trace[-1]["pipeline"]).steps)
    experiment.main(["compare", str(stage), str(out), "--pipeline", passes, "--check", "0"])
    assert "Verified replay" in capsys.readouterr().out
    assert json.loads((out / "report.json").read_text())[0]["identical"]

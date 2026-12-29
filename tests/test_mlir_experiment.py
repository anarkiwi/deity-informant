"""Offline pass isolation and guarded replay of the original translation."""

import json

import pytest

from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import experiment, mlir

SOURCE = """module {
  func.func @read(%x: i8) -> i8 {
    %z = arith.constant 0 : i8
    %v = arith.addi %x, %z : i8 loc("0x1000")
    return %v : i8
  }
}
"""


def test_omitted_pass_and_source_location(prefix, tmp_path):
    cmd = ["mlir-opt", "--canonicalize", "--cse", *mlir.PRINT]
    with experiment.capture(tmp_path) as stages:
        expected = mlir.run(prefix, cmd, SOURCE)
    assert len(stages) == 1
    stage = tmp_path / "0"
    assert (stage / "baseline.mlir").read_text() == expected
    rows = experiment.compare(stage, tmp_path / "out", omit=True, pc=0x1000)
    assert rows[1]["sites"] == {"0x1000 arith.addi": 1}
    assert rows[2]["identical"]
    with experiment.substitute(stage, rows[1]["passes"]):
        assert "arith.addi" in mlir.run(prefix, cmd, SOURCE)
    with pytest.raises(ValueError, match="changed"), experiment.substitute(stage, []):
        mlir.run(prefix, cmd, SOURCE + "\n")
    with pytest.raises(ValueError, match="did not reach"), experiment.substitute(stage, []):
        pass
    assert mlir.experiment.get() is None


@pytest.mark.usefixtures("prefix")
def test_checked_pipeline_replay(tmp_path, capsys):
    experiment.main(["capture", "timer", str(tmp_path)])
    stage = tmp_path / "0"
    out = tmp_path / "out"
    trace = experiment.compare(stage, out)
    assert trace[-1]["identical"]
    assert trace[0]["ops"]["memref.load"] > trace[-1]["ops"]["memref.load"]
    passes = ",".join(flag.removeprefix("--") for flag in trace[-1]["passes"])
    experiment.main(["compare", str(stage), str(out), "--pipeline", passes, "--check", "0"])
    assert "Verified replay" in capsys.readouterr().out
    assert json.loads((out / "report.json").read_text())[0]["identical"]

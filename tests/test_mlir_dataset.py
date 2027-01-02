"""Structured stage exports from saved optimizer experiments."""

import hashlib
import json

import pytest

from test_unused import fixture_tools  # noqa: F401  pylint: disable=unused-import
from llvm_irbridge import MLIR, record

from deity_informant.cgen import dataset

SOURCE = """module {
  func.func private @external()
  func.func @choose(%m: memref<4xi8>, %i: index, %cond: i1) -> i8 {
    %v = memref.load %m[%i] : memref<4xi8> loc("0x1234")
    %z = arith.constant 0 : i8
    %sum = arith.addi %v, %z : i8
    cf.cond_br %cond, ^yes, ^no
  ^yes:
    memref.store %sum, %m[%i] : memref<4xi8> loc("0x1234")
    return %sum : i8
  ^no:
    return %z : i8
  }
}
"""


def test_capture_export(tools, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with record("saved"):
        tools.read(SOURCE, MLIR.module("canonicalize"))
    case = {"case": {"name": "choose", "source": "private source"}, "metrics": {"plays": 7}}
    (tmp_path / "saved/case.json").write_text(json.dumps(case))
    dataset.main(["saved", "--out", "rows.jsonl"])
    raw = (tmp_path / "rows.jsonl").read_text()
    assert "private source" not in raw
    row = json.loads(raw)
    assert row["case_id"] == "choose" and row["metrics"] == {"plays": 7}
    assert row["stage"] == 0 and row["path"] == str(tmp_path / "saved/0")
    assert row["pipeline"] == "builtin.module(canonicalize)"
    before, after = row["input"], row["baseline"]
    assert before["sha256"] == hashlib.sha256(SOURCE.encode()).hexdigest()
    assert after["sha256"] == hashlib.sha256((tmp_path / "saved/0/stdout").read_bytes()).hexdigest()
    assert before["functions"] == 1 and before["blocks"] == 3 and before["edges"] == 2
    assert before["ops"]["arith.addi"] == 1 and "arith.addi" not in after["ops"]
    assert before["memory_by_pc"] == {"0x1234": {"memref.load": 1, "memref.store": 1}}


def test_generic_stages_without_manifest(tmp_path):
    generic = (
        b'"builtin.module"() ({\r\n'
        b'  "func.func"() <{function_type = (index) -> i8, sym_name = "read"}> ({\r\n'
        b"  ^bb0(%i: index):\r\n"
        b'    %v = "func.call"(%i) <{callee = @__ld.M}> : (index) -> i8\r\n'
        b'    "func.return"(%v) : (i8) -> ()\r\n'
        b"  }) : () -> ()\r\n"
        b'  "func.func"() <{function_type = (index) -> i8, sym_name = "__ld.M", '
        b'sym_visibility = "private"}> ({}) : () -> ()\r\n'
        b"}) : () -> ()\r\n"
    )
    optimize = ["mlir-opt", MLIR.module().flag()]
    for name in ("a/10", "a/2", "b/0", "b/1"):
        stage = tmp_path / name
        stage.mkdir(parents=True)
        argv = ["mlir-translate"] if name == "b/1" else optimize
        (stage / "command.json").write_text(json.dumps({"argv": argv}))
        for file in ("input", "stdout"):
            (stage / file).write_bytes(generic)
    (tmp_path / "a/report").mkdir()
    out = tmp_path / "stages.jsonl"
    dataset.main([str(tmp_path / "b"), str(tmp_path / "a"), "--out", str(out)])
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r["case_id"], r["stage"]) for r in rows] == [("b", 0), ("a", 2), ("a", 10)]
    assert all(r["metrics"] == {} for r in rows)
    assert rows[0]["input"]["sha256"] == hashlib.sha256(generic).hexdigest()
    assert rows[0]["baseline"]["memory_by_pc"] == {"unknown": {"func.call @__ld.M": 1}}


def test_empty_stage(tmp_path):
    path = tmp_path / "input.mlir"
    path.touch()
    with pytest.raises(ValueError, match="empty MLIR capture"):
        dataset.profile(path)

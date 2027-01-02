"""Check that stage parity includes scope, discovery evidence and execution."""

import json
import shutil

import pytest

import analysis_snapshot as snapshot
from test_cgen import fixture_tools  # pylint: disable=unused-import
from deity_informant import NATIVE, wholeprog

pytestmark = pytest.mark.skipif(not NATIVE or not shutil.which("gcc"), reason="native lift and gcc")


@pytest.fixture(scope="module", name="reference")
def fixture_reference(tools, tmp_path_factory):
    path = tmp_path_factory.mktemp("snapshots") / "baseline"
    cases = path.with_suffix(".json")
    cases.write_text(json.dumps(["lookup_tables", "patched_opcodes"]))
    snapshot.main(["capture", str(path), "--manifest", str(cases), "--workers", "1"])
    return path


def read(path):
    return list(snapshot._read(path))


@pytest.mark.timeout(120)
def test_repeat(reference, tmp_path):
    full = tmp_path / "full"
    snapshot.main(["capture", str(full)])
    rows = read(full)
    assert {r["case"] for r in rows} == set(snapshot.analysis_cases.CASES)
    assert all(r["data"][-1]["reason"] == "accepted" for r in rows if r["phase"] == "discovery")
    assert any(r["ordinal"] == 1 for r in rows)
    manifest = tmp_path / "cases"
    selected = ["lookup_tables", "patched_opcodes"]
    manifest.write_text(json.dumps(selected))
    sample = tmp_path / "sample"
    command = [
        "capture",
        str(sample),
        "--manifest",
        str(manifest),
        "--workers",
        "2",
        "--window",
        "2",
    ]
    snapshot.main(command)
    assert read(sample) == [r for name in selected for r in rows if r["case"] == name]
    snapshot.main(["compare", str(reference), str(sample)])
    assert sample.read_bytes() == reference.read_bytes()
    with pytest.raises(FileExistsError):
        snapshot.main(command)
    manifest.write_text(json.dumps(selected * 2))
    with pytest.raises(ValueError, match="unique"):
        snapshot.main(command)


def test_failure_resets_observer(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("lift failed")

    monkeypatch.setattr(snapshot.cgen, "translate", fail)
    path = tmp_path / "out"
    with pytest.raises(RuntimeError, match="lift failed"):
        snapshot.main(["capture", str(path), "--workers", "1"])
    assert wholeprog.analysis_observer.get() is None and not path.exists()


def reject(reference, candidate, rows, pattern):
    candidate.write_text("".join(snapshot.encode(row) + "\n" for row in rows))
    with pytest.raises(ValueError, match=pattern):
        snapshot.compare(reference, candidate)


@pytest.mark.parametrize("key", ["image", "scope", "entries", "settings", "calls", "volatile"])
def test_scope(reference, tmp_path, key):
    rows = read(reference)
    first = rows[0]
    if key in first:
        first[key] = "0" * 64
    else:
        first["data"][key] = None
    reject(reference, tmp_path / "bad", rows, "input.*" + key)


def test_access_diagnostic(reference, tmp_path):
    rows = read(reference)
    variant = next(v for v in rows[2]["data"][-1]["variants"] if v["accesses"])
    variant["accesses"][0]["addr"][0] += 1
    reject(reference, tmp_path / "bad", rows, rf"discovery.*pc.*{variant['pc']}.*ordinal.*addr")


def test_structure(reference, tmp_path):
    rows = read(reference)
    path = tmp_path / "bad"
    reject(reference, path, rows[:-1], "incomplete")
    reject(reference, path, rows[:1] + rows[2:], "expected.*native-input")
    reject(reference, path, rows[:2] + rows[1:], "expected.*discovery")
    reject(reference, path, rows[:1] + rows, "duplicate case")
    reject(reference, path, [r for r in rows if r["case"] != rows[-1]["case"]], "missing row")
    rows[2]["image"] = "wrong"
    reject(reference, path, rows, "inconsistent input")
    rows[0]["version"] += 1
    reject(reference, path, rows, "invalid schema")
    path.write_text('{"case":"a","case":"b"}')
    with pytest.raises(ValueError, match="duplicate JSON"):
        read(path)


def test_source_identity(reference):
    stages = {r["phase"]: r["data"] for r in read(reference) if r["case"] == "lookup_tables"}
    modules = stages["mlir"]
    info = {"headers": {m["state"]: "" for m in modules}, "source_maps": {}}
    with pytest.raises(ValueError, match="lost tables"):
        snapshot._origins(modules, info)

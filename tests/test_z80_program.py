"""Cross-check complete machine-independent Z80 workloads against a separate emulator."""

from importlib import import_module
import json
import os
from pathlib import Path
import shutil

import deity_informant_ir as ir
import pytest

from deity_informant.portable import Batch, Program
from deity_informant.portable_replay import compiled

corpus = pytest.importorskip("deity_informant_z80.corpus")
pytest.importorskip("z80")
suite = import_module("portable_corpus")


def _new():
    return Program(suite.Z80, register_bytes=corpus.REGISTERS.size, fetch_bytes=4)


def test_synthetic():
    cases = list(corpus.synthetic())
    reports = suite.exercise(cases, native=bool(shutil.which("mlir-opt")), progress=False)
    assert {name for r in reports for name in r["cases"]} == {c.name for c in cases}
    dispatch = next(r for r in reports if r["cases"][0].startswith("dispatch-"))
    assert dispatch["lifted_variants"] > dispatch["static_sites"]
    assert dispatch["unvisited"] == []
    loop = next(r for r in reports if r["cases"] == ["stream-256"])
    assert loop["steps"] == 2 + 5 * 256 and loop["multi_target_conditions"] == 1


def test_generated():
    cases = list(corpus.generated())
    reports = suite.exercise(cases, native=bool(shutil.which("mlir-opt")), progress=False)
    assert len(reports) == 4
    assert len({case.expected for case in cases}) == 1
    assert len({row["code"] for row in reports}) == 4


def test_reproduce_generated_input(tmp_path):
    path = tmp_path / "results.json"
    case = "generated-9-3-loop"
    suite.main(["--ir-only", "--seed", "9", "--depth", "3", "--case", case, "--report", str(path)])
    (row,) = json.loads(path.read_text())
    assert row["cases"] == [case]
    assert row["multi_target_conditions"] and row["steps"] > row["executed_variants"]
    with pytest.raises(SystemExit):
        suite.main(["--depth", "0"])
    with pytest.raises(SystemExit):
        suite.main(["--case", "missing"])


@pytest.mark.parametrize("cases", [corpus.zx0, corpus.sdcc, corpus.libc])
def test_compiled_fixtures(cases):
    if "Z80_CORPUS" not in os.environ:
        pytest.skip("set Z80_CORPUS to the prepared fixture cache")
    inputs = list(cases(Path(os.environ["Z80_CORPUS"])))
    reports = suite.exercise(inputs, progress=False)
    assert sum(len(r["cases"]) for r in reports) == len(inputs) > 0


def test_mutable_code_has_guarded_variants():
    case = next(c for c in corpus.synthetic() if c.name == "patch-operand")
    program = _new()
    before = program.discover(case.memory, [case.entry])
    args = case.memory, case.registers, case.entry, case.stop
    with pytest.raises(ValueError, match="unlifted"):
        program.run(*args, limit=case.limit)
    result = program.run(*args, limit=case.limit, discover=True)
    assert result.memory[case.expected[0] : case.expected[0] + 3] == b"ABC"
    graph = program.graph()
    assert graph.revision != before.revision
    assert len(graph.instructions) == len(before.instructions) + 3
    assert any(e.target is None and e.reason.startswith("guard") for e in graph.edges)
    assert program.run(*args, limit=result.steps) == result


def test_wrapping_port_stream():
    case = next(c for c in corpus.synthetic() if c.name == "stream-1")
    program = _new()
    graph = program.discover(case.memory, [case.entry])
    assert any(len(i.bytes) == 2 for i in graph.instructions)
    args = case.memory, case.registers, case.entry, case.stop
    with pytest.raises(ValueError, match="missing"):
        program.run(*args, limit=case.limit)
    result = program.run(*args, limit=case.limit, inputs=b"\x40")
    assert result.ports == (("in", 0x4000, 0x40), ("out", 0x4000, 0x40))
    assert result.memory[0x4000] == 0x40
    if shutil.which("mlir-opt"):
        with compiled(program) as runner:
            with pytest.raises(ValueError, match="missing"):
                runner.run(*args, limit=case.limit)
            with pytest.raises(ValueError, match="unused"):
                runner.run(*args, limit=case.limit, inputs=b"ab")
            with pytest.raises(ValueError, match="limit"):
                runner.run(*args, limit=-1)
            assert runner.run(*args, limit=case.limit, inputs=b"\x40") == result
        with pytest.raises(RuntimeError, match="closed"):
            runner.run(*args, limit=case.limit)


def test_batch_uses_ordered_access_keys_and_rejects_foreign_images():
    inputs = [c for c in corpus.synthetic() if c.name in ("stream-1", "negate-1")]
    batch = Batch(_new(), "z80", inputs)
    snapshot = batch.snapshot()
    assert ir.decode(ir.encode(snapshot)) == snapshot
    events = snapshot.evidence[0].events
    ports = {
        ir.AccessKey(ins.site, a.operation, a.ordinal)
        for ins in snapshot.graph.instructions
        for a in ins.accesses
        if a.role == "port"
    }
    assert [(e.effect, e.value) for e in events if e.access in ports] == [
        ("address", 0x4000),
        ("read", 0),
        ("address", 0),
        ("write", 0),
    ]
    assert [e.value for e in events if e.effect == "transfer"][-1] == inputs[-1].stop
    scope = batch.scope
    assert batch.execute(scope, reversed(scope.states))[0].state == inputs[-1].name
    with pytest.raises(ValueError, match="scope"):
        batch.execute(None, scope.states)
    with pytest.raises(ValueError, match="unknown"):
        batch.execute(scope, [ir.State("elsewhere", scope.image)])
    with pytest.raises(ValueError, match="image"):
        batch.execute(scope, [ir.State(inputs[0].name, "0" * 64)])
    with pytest.raises(ValueError, match="unique"):
        Batch(_new(), "z80", inputs * 2)
    with pytest.raises(ValueError, match="empty"):
        Batch(_new(), "z80", [])

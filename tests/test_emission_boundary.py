"""The pre-print layout and optional optimizer-to-printer diagnostics."""

import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

import test_cell_reach as reach
import test_cgen as cg
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen
from deity_informant.cgen import boundary, planner, representation

pytestmark = cg.pytestmark


@pytest.mark.parametrize(
    "split,lines", [(False, False), (True, True), (True, False), (False, True)]
)
def test_render_snapshot(prefix, tmp_path, split, lines):
    img, labels, loaded = cg.assemble(cg.SHAREDOUT)
    entries, states, name = cg.starts(img, labels, ("init", "play", "poke"), 0, range(2))
    with planner.capture(boundary=True) as checkpoints:
        source, _, info = cgen.translate(
            img,
            entries,
            [cg.W.IO],
            loaded=loaded,
            header="t.h",
            prefix=prefix,
            states=states,
            prologue=name,
            split=split,
            lines=lines,
        )
    assert len(checkpoints) == 1
    record = checkpoints[0]
    data = record["boundary"]
    assert data["optimizer"]["ops"]["func.func"] >= 3
    assert "io_write" in data["storage_plan"]["references"]
    targets = [op for op in record["stages"]["plan"] if op["kind"] == "@io_write"]
    assert targets and all(
        op["target"] == ["io"] and op["interval"] == [0xC000, 0xC000] for op in targets
    )
    assert planner.replay(json.loads(json.dumps(record))) == (source, info["headers"])
    if split and lines:
        path = tmp_path / "boundary.json"
        path.write_text(json.dumps(record))
        result = subprocess.run(
            [sys.executable, "-m", "deity_informant.cgen.planner", str(path), "--replay"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.stdout.strip() == record["output"]


def test_access_identities(prefix):
    with planner.capture(boundary=True) as results:
        _, _, source, info = reach.lifted(prefix, reach.patched_operand(["arg+1"]))
    assert len(results) == 1
    checkpoint = results[0]
    assert planner.replay(checkpoint) == (source, info["headers"])
    data = checkpoint["boundary"]
    assert len(data["storage_plan"]["states"]) == 2
    accesses = checkpoint["stages"]["mlir"]
    assert len(set(op["operation"] for op in accesses)) == len(accesses) > 0
    with pytest.raises(ValueError, match="access identity"):
        boundary.verify(data, [*accesses, accesses[0]])
    bad = deepcopy(checkpoint)
    bad["boundary"]["optimizer"]["module"] += "\n"
    with pytest.raises(ValueError, match="differs"):
        planner.verify(bad)


def test_layout_snapshot():
    block = representation.Placement(0, 1024, "obj", (("alias", 2),))
    state = representation.State(((0, ((1024, 1028),)),), ((1, (1024, 1026)),), (block,))
    packs, extents, at = state.layout()
    packs.clear()
    extents.clear()
    at[0]["unfolded"].clear()
    assert state.layout() == (
        {0: ((1024, 1028),)},
        {1: (1024, 1026)},
        {0: {"addr": 1024, "object": "obj", "unfolded": {"alias": 2}}},
    )
    with pytest.raises(FrozenInstanceError):
        setattr(state, "placed", None)


def test_fixture_checks():
    with pytest.raises(ValueError, match="unsupported emission"):
        boundary.render({"schema": 0})
    with pytest.raises(ValueError, match="unsupported C node"):
        boundary.render(
            {"schema": 1, "records": [], "lines": None, "files": [[None, [{"node": "Bogus"}]]]}
        )


def test_portable_export(prefix, tmp_path, capsys):
    with planner.capture(boundary=True) as results:
        reach.lifted(prefix, reach.patched_operand(["arg+1"]))
    record = results[0]
    modules = record["boundary"]["portable"]
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(record))
    planner.main([str(path), "--portable", "1"])
    assert capsys.readouterr().out == modules[1]["module"]
    with pytest.raises(SystemExit):
        planner.main([str(path), "--portable", "-1"])
    modules[1]["module"] += "\n"
    with pytest.raises(ValueError, match="portable module differs"):
        planner.verify(record)
    modules.pop()
    with pytest.raises(ValueError, match="portable state mismatch"):
        planner.verify(record)

"""tools/liftref.py: the lifted-program dump and its diff."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import liftref  # noqa: E402 pylint: disable=wrong-import-position,import-error


class _Prog:  # pylint: disable=too-few-public-methods
    def __init__(self, n):
        self.stats = {"ops": n}
        self.starts = {n, 1}
        self.backend = "jit"
        self._private = 0

    def call(self):
        return self.stats


def test_snapshot_keeps_the_lift_not_the_run_state():
    snap = liftref.snapshot(_Prog(3))
    assert snap == {"stats": {"ops": 3}, "starts": [1, 3]}


def test_wrap_dumps_each_lift_by_its_arguments_and_undoes(tmp_path):
    native = SimpleNamespace(lift_program=_Prog, lift_many=lambda ns: [_Prog(n) for n in ns])
    inner = (native.lift_program, native.lift_many)
    undo = liftref.wrap(native, tmp_path)
    assert native.lift_program(2).stats == {"ops": 2}
    native.lift_program(2)
    assert [p.stats["ops"] for p in native.lift_many([4, 5])] == [4, 5]
    files = sorted(tmp_path.glob("*.json"))
    assert len(files) == 2
    got = sorted(len(json.loads(f.read_text())) for f in files)
    assert got == [1, 2]
    undo()
    assert (native.lift_program, native.lift_many) == inner


def test_diff_counts_changed_and_missing_programs(tmp_path, capsys):
    for name, progs in (("ref", {"a": 1, "b": 2}), ("new", {"a": 1, "b": 3, "c": 4})):
        native = SimpleNamespace(lift_program=_Prog, lift_many=list)
        liftref.wrap(native, tmp_path / name / "progs")
        for n in progs.values():
            native.lift_program(n)
    assert liftref.main(["diff", str(tmp_path / "ref"), str(tmp_path / "ref")]) == 0
    assert liftref.main(["diff", str(tmp_path / "ref"), str(tmp_path / "new")]) == 1
    out = capsys.readouterr().out
    assert "only in" in out and "3 differing of 1 common files" in out
    assert liftref.count(tmp_path / "new") == 3


def test_plugin_is_inert_without_a_dump(monkeypatch):
    monkeypatch.delenv(liftref.DUMP, raising=False)
    config = SimpleNamespace(add_cleanup=lambda f: pytest.fail("patched"))
    liftref.pytest_configure(config)


def test_plugin_dumps_a_native_lift(tmp_path, monkeypatch):
    native = pytest.importorskip("deity_informant._native")
    from deity_informant import wholeprog  # pylint: disable=import-outside-toplevel

    cleanups, before = [], native.lift_program
    monkeypatch.setenv(liftref.DUMP, str(tmp_path))
    liftref.pytest_configure(SimpleNamespace(add_cleanup=cleanups.append))
    try:
        img = bytearray(0x10000)
        img[0x1000:0x1004] = bytes([0xA9, 0x05, 0x60, 0x00])  # LDA #5; RTS
        prog = wholeprog.lift(bytes(img), [0x1000], [])
        wholeprog.lift(bytes(img), [0x1000], [], _session=native.LiftSession())
    finally:
        for f in cleanups:
            f()
    (dump,) = tmp_path.glob("*.json")
    (snap,) = json.loads(dump.read_text())
    assert snap["entries"] == prog.entries and "backend" not in snap
    assert native.lift_program is before

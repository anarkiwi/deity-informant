"""Certified evidence of a synthetic routine with grouped writes and a patched operand."""

from types import SimpleNamespace

import pytest

from deity_informant.cgen import harness
from deity_informant.smc.asm import assemble
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases


def test_checked_playroutine():
    case = next(c for c in cases() if c.name == "operand")
    _, labels = assemble(case.source, case.origin)
    report = exercise(case)
    assert report["smc"]["operands"] == [labels["mask"] + 1]
    assert report["smc"]["opcodes"] == []
    assert report["smc"]["promotion"]["scalars"] == 1
    assert report["metrics"]["unlifted_smc_operands"] == 0
    assert report["metrics"]["certified_io_sites"] > 0
    assert report["metrics"]["io_sites"] == len(report["io"])
    assert "smc/operand" in report["signatures"]


def test_grouped_registers():
    case = next(c for c in cases() if c.name == "reverse")
    report = exercise(case)
    assert report["io_addresses"] == [0xD400, 0xD407, 0xD40E]
    assert "write/io/absy/multi-address" in report["signatures"]


def test_incomplete_replay_fails(monkeypatch):
    case = next(cases())
    result = SimpleNamespace(calls=case.plays)
    monkeypatch.setattr(harness, "translate_and_replay", lambda *args, **kwargs: result)
    with pytest.raises(AssertionError, match="replayed"):
        exercise(case)

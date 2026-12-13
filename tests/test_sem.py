"""di-sem (``crates/di-sem``) against :mod:`deity_informant.flow.semantics`: two readings of
the same P-Code templates, one in Rust and one in Python, agree on every opcode."""

import sys
from pathlib import Path

import pytest

from deity_informant import NATIVE
from deity_informant.flow import semantics

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gen_sem  # noqa: E402  pylint: disable=wrong-import-position

native = pytest.mark.skipif(not NATIVE, reason="needs the native extension")


def test_checked_in_names_are_current():
    assert gen_sem.main(["--check"]) == 0


def test_check_reports_stale_and_write_refreshes(tmp_path, monkeypatch):
    out = tmp_path / "names_gen.rs"
    monkeypatch.setattr(gen_sem, "OUT", out)
    assert gen_sem.main(["--check"]) == 1
    assert gen_sem.main([]) == 0
    assert gen_sem.main(["--check"]) == 0


def _sem(op):
    from deity_informant import _native  # pylint: disable=import-outside-toplevel

    return _native.sem(op)


@native
@pytest.mark.parametrize("op", range(256))
def test_dependences_and_roles_agree(op):
    got = _sem(op)
    outs, addrs = semantics.deps(op)
    assert got["deps"] == outs
    assert [tuple(a) for a in got["addrs"]] == [tuple(a) for a in addrs]
    assert got["trees"] == semantics._compile(op)[2]  # pylint: disable=protected-access
    role = semantics.role(op)._asdict()
    role["ctrl"] = role["ctrl"][0]
    assert got["role"] == role


@native
def test_bit_rules_name_their_gate():
    rules = {(d, s): (rows, gate) for d, s, rows, gate in _sem(0x29)["bits"]}
    rows, gate = rules[(0, 0)]
    assert gate == 16 and rows == sum(1 << 9 * i for i in range(8))

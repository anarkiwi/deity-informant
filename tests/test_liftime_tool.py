"""tools/liftime.py: lift phase timing."""

# pylint: disable=no-member,import-error

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
# pylint: disable=wrong-import-position,import-error
import liftime  # noqa: E402


def test_clock_times_wrapped_functions_and_their_importers(monkeypatch):
    mod = types.ModuleType("liftime_probe")
    mod.work = lambda n: n * 2
    holder = types.ModuleType("liftime_holder")
    holder.work = mod.work
    monkeypatch.setitem(sys.modules, "liftime_probe", mod)
    monkeypatch.setitem(sys.modules, "liftime_holder", holder)
    clock = liftime.Clock()
    clock.wrap("states", "liftime_probe", "work")
    clock.wrap("states", "liftime_probe", "work")
    clock.wrap("missing", "liftime_absent_module", "work")
    clock.wrap("missing", "liftime_probe", "absent")
    assert mod.work(3) == 6 and holder.work(1) == 2
    got = clock.report()
    assert list(got) == ["states"] and got["states"]["n"] == 2
    clock.lifts = [{"a": 1, "b": 2}, {"a": 1, "b": 3}, None]
    assert clock.changed() == [["b"]]


def test_table_lists_phases_and_parts():
    results = {
        "t/detected": {"wall": 2.0, "certify": {"s": 1.5, "n": 1}, "times": {"lift": 0.5}},
        "u/none": {
            "wall": 1.0,
            "lift.wholeprog": {"s": 0.25, "n": 2},
            "native0": {"vsa": 0.2},
            "cost0": {"calls": 4096},
        },
    }
    text = liftime.table(results).splitlines()
    assert text[0] == "| phase | t/detected | u/none |"
    assert "| wall | 2.00 | 1.00 |" in text
    assert "| certify | 1.50 |  |" in text
    assert "| lift.wholeprog |  | 0.25 (2) |" in text
    assert "| times.lift | 0.50 |  |" in text and "| native0.vsa |  | 0.20 |" in text
    assert "| cost0.calls |  | 4096 |" in text


def test_cost_sums_each_states_counts():
    """A certification's counts are its states' cost records summed; none without records."""
    rec = {"calls": 3, "situations": 2, "compositions": 1, "restored": 0, "repeated": {"calls": 1}}
    facts = types.SimpleNamespace(certificates=[{"cost": rec}, {"cost": rec}, {}])
    assert liftime.cost_of(facts) == {
        "calls": 6,
        "situations": 4,
        "compositions": 2,
        "restored": 0,
        "repeated": 2,
        "states": 2,
    }
    assert not liftime.cost_of(types.SimpleNamespace(certificates=[{}]))
    assert not liftime.cost_of(object())


def test_psid_of_reads_a_named_path(tmp_path):
    p = tmp_path / "x.sid"
    p.write_bytes(b"PSID")
    assert liftime.psid_of(tmp_path, f"tune={p}") == ("tune", b"PSID")


def test_same_writes_each_output_and_compares_all_of_them(tmp_path):
    texts = ("int c;", "int h;", "[]", "[]", "[]")
    assert liftime.same(texts, tmp_path / "a", None) is None
    assert [(tmp_path / "a" / f).read_text() for f in liftime.OUTPUTS] == list(texts)
    assert liftime.same(texts, None, tmp_path / "a") is True
    assert liftime.same(("int c;", "int h;", "[1]", "[]"), None, tmp_path / "a") is False
    assert liftime.same(("int c;", "int h;", "[]", "[1]"), None, tmp_path / "a") is False


def test_plain_orders_mappings_and_sets():
    v = {"b": {2, 1}, "a": (frozenset({3}), [{"x": 1}])}
    assert liftime.plain(v) == [["a", [[3], [[["x", 1]]]]], ["b", [1, 2]]]

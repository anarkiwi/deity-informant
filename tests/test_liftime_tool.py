"""tools/liftime.py: lift phase timing."""

# pylint: disable=no-member,import-error

import json
import sys
import types

import liftime
import pytest

from deity_informant import NATIVE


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


@pytest.mark.skipif(not NATIVE, reason="lift timing needs the native extension")
def test_batch_profiles_and_compares_in_input_order(tmp_path, monkeypatch, capsys):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "cgenref.py").write_text('raise ImportError("wrong reference tool")\n')
    monkeypatch.setattr(sys, "path", sys.path.copy())
    (tools / "runscope.py").write_text(
        "from collections import namedtuple\nAsked = namedtuple('Asked', 'mode calls hvsc')\n"
    )
    (tools / "tabletruth.py").write_text("def export(name): return name\n")
    (tools / "transliterate.py").write_text("""
def song_states(tables):
    return tables

def tables_arg(mode):
    return mode

def transliterate(psid, header, *, tables, scope):
    mode = song_states(tables)
    if psid == b"bad":
        raise ValueError("invalid tune")
    return f"{psid.decode()}:{mode}:{scope.calls}", header, {"extents": [1, 2]}
""")
    (tmp_path / "x").write_bytes(b"ok")
    (tmp_path / "y").write_bytes(b"bad")
    out, profiles, result = tmp_path / "out", tmp_path / "profiles", tmp_path / "result.json"
    argv = [
        str(tmp_path),
        f"y={tmp_path / 'y'}",
        f"x={tmp_path / 'x'}",
        "--jobs",
        "2",
        "--window",
        "2",
        "--modes",
        "none,oracle",
        "--calls",
        "17",
        "--json",
        str(result),
    ]
    liftime.main(argv + ["--out", str(out), "--cprofile", str(profiles)])
    rows = json.loads(result.read_text())
    assert list(rows) == ["y/none", "y/oracle", "x/none", "x/oracle"]
    assert rows["y/none"] == {"error": "ValueError: invalid tune"}
    assert rows["x/oracle"]["states"]["n"] == rows["x/none"]["states"]["n"] == 1
    assert (out / "x/oracle/gen.c").read_text() == "ok:x:17"
    assert (out / "x/none/gen.c").read_text() == "ok:none:17"
    assert sorted(p.name for p in profiles.iterdir()) == ["x-none.pstats", "x-oracle.pstats"]
    liftime.main(argv + ["--against", str(out)])
    assert json.loads(result.read_text())["x/none"]["identical"]
    output = capsys.readouterr().out
    assert "| phase | x/none | x/oracle |" in output
    assert f"identical to {out}: 2/4" in output


def test_repeated_destinations_and_sampler_are_serial(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, "runscope", types.SimpleNamespace(Asked=lambda *a: a))
    monkeypatch.setattr(liftime, "PHASES", ())
    monkeypatch.setattr(liftime, "native_phases", lambda: {})
    monkeypatch.setitem(sys.modules, "tabletruth", types.SimpleNamespace())
    translator = types.SimpleNamespace(
        tables_arg=str,
        transliterate=lambda psid, header, **_: (psid.decode(), header, {}),
    )
    monkeypatch.setitem(sys.modules, "transliterate", translator)
    commands = []

    def sample(cmd, **_):
        commands.append(cmd)
        return types.SimpleNamespace(returncode=2, stderr=b"unavailable")

    monkeypatch.setattr(liftime.subprocess, "run", sample)
    (tmp_path / "a").write_bytes(b"first")
    (tmp_path / "b").write_bytes(b"last")
    liftime.main(
        [
            str(tmp_path),
            f"song={tmp_path / 'a'}",
            f"song={tmp_path / 'b'}",
            "--workers",
            "2",
            "--pyspy",
            str(tmp_path),
            "--calls",
            "9",
            "--out",
            str(tmp_path),
        ]
    )
    liftime._clock.cache_clear()
    assert (tmp_path / "song/detected/gen.c").read_text() == "last"
    assert len(commands) == 2
    assert all(cmd[-4:] == ["--workers", "1", "--calls", "9"] for cmd in commands)
    messages = capsys.readouterr()
    assert "running lifts serially" in messages.err
    assert "py-spy exited 2: unavailable" in messages.out

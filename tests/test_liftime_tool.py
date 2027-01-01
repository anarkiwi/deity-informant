"""tools/liftime.py: lift phase timing."""

# pylint: disable=no-member,import-error

import json
import types

from pypsid import write_psid
import pytest

import liftime
from deity_informant import NATIVE
from deity_informant.smc import asm
from deity_informant.smc.asm import hi


def test_clock_times_wrapped_functions_and_their_importers():
    original = asm.hi
    with liftime.Clock() as clock:
        clock.wrap("states", asm.__name__, "hi")
        clock.wrap("states", asm.__name__, "hi")
        clock.wrap("missing", "liftime_absent_module", "hi")
        clock.wrap("missing", asm.__name__, "absent")
        assert asm.hi(0x1234) == 0x12 and hi(0x5678) == 0x56
        got = clock.report()
        assert list(got) == ["states"] and got["states"]["n"] == 2
        clock.lifts = [{"a": 1, "b": 2}, {"a": 1, "b": 3}, None]
        assert clock.changed() == [["b"]]
    assert asm.hi is hi is original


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


def test_psid_of_parses_a_named_path(tmp_path):
    p = tmp_path / "x.sid"
    assert liftime.psid_of(str(p)) == ("x", p)
    assert liftime.psid_of(f"tune={p}") == ("tune", p)
    with pytest.raises(ValueError, match="invalid output name"):
        liftime.psid_of(f"../tune={p}")


def test_same_writes_each_output_and_compares_all_of_them(tmp_path):
    texts = ("int c;", "int h;", "[]", "[]", "[]")
    assert liftime.same(texts, tmp_path / "a", None) is None
    assert [(tmp_path / "a" / f).read_text() for f in liftime.OUTPUTS] == list(texts)
    assert liftime.same(texts, None, tmp_path / "a") is True
    for i in range(len(texts)):
        changed = [*texts]
        changed[i] += " "
        assert liftime.same(changed, None, tmp_path / "a") is False


def test_plain_orders_mappings_and_sets():
    v = {"b": {2, 1}, "a": (frozenset({3}), [{"x": 1}])}
    assert liftime.plain(v) == [["a", [[3], [[["x", 1]]]]], ["b", [1, 2]]]


def _tune(path):
    image, labels = asm.assemble("""
init:   STA $20
        RTS
play:   INC $20
        LDA $20
        AND #3
        TAX
        LDA data,X
        STA $D400
        RTS
data:   .byte 2,4,6,8
end:
""")
    path.write_bytes(
        write_psid(
            load=4096,
            init=labels["init"],
            play=labels["play"],
            songs=2,
            start_song=2,
            image=bytes(image[4096 : labels["end"]]),
        )
    )
    return {"tables": [{"start": labels["data"], "end": labels["end"]}]}


@pytest.mark.skipif(not NATIVE, reason="lift timing needs the native extension")
def test_start_song_uses_certified_default_scope(tmp_path):
    tune = tmp_path / "input.sid"
    _tune(tune)
    result = tmp_path / "report.json"
    liftime.main([str(tune), "--json", str(result), "--out", str(tmp_path)])
    row = json.loads(result.read_text())["input/detected"]
    assert row["states"]["n"] == 1
    assert row["lift.wholeprog"]["n"] == len([k for k in row if k.startswith("native")])
    assert row["cost0"]["states"] == 1
    (facts,) = json.loads((tmp_path / "input/detected/facts.json").read_text())
    (certificate,) = dict(facts)["certificates"]
    assert dict(certificate)["form"] == "certificate"


@pytest.mark.skipif(not NATIVE, reason="lift timing needs the native extension")
def test_batch_profiles_and_compares_in_input_order(tmp_path, capsys):
    tune = tmp_path / "input.sid"
    bad = tmp_path / "bad.sid"
    bad.write_bytes(b"bad")
    oracle = tmp_path / "oracle"
    oracle.mkdir()
    (oracle / "x.json").write_text(json.dumps(_tune(tune)))
    (oracle / "bad.json").write_text('{"tables": []}')
    out, profiles, result = tmp_path / "out", tmp_path / "profiles", tmp_path / "result.json"
    modes = ("detected", "none", "oracle")
    argv = [
        str(bad),
        f"x={tune}",
        "--jobs",
        "2",
        "--window",
        "2",
        "--modes",
        ",".join(modes),
        "--oracle",
        str(oracle),
        "--calls",
        "4",
        "--json",
        str(result),
    ]
    liftime.main(argv + ["--song", "2", "--out", str(out), "--cprofile", str(profiles)])
    rows = json.loads(result.read_text())
    assert list(rows) == [f"{name}/{mode}" for name in ("bad", "x") for mode in modes]
    for mode in modes:
        assert "sid" in rows[f"bad/{mode}"]["error"].lower()
        row = rows[f"x/{mode}"]
        assert row["states"]["n"] == row["certify"]["n"] == 1
        assert row["cost0"]["states"] == 1 and row["cost0"]["calls"] == 4
        folder = out / "x" / mode
        source = (folder / "gen.c").read_text()
        assert "void play(" in source and "io_write(" in source
        assert "void init(" in (folder / "gen.h").read_text()
        (facts,) = json.loads((folder / "facts.json").read_text())
        (certificate,) = dict(facts)["certificates"]
        assert dict(certificate)["calls"] == 4
    assert rows["x/oracle"]["lift.declared"]["n"] > 0
    assert rows["x/detected"]["lift.tables"]["n"] > 0
    assert {p.name for p in profiles.iterdir()} == {f"x-{mode}.pstats" for mode in modes}
    liftime.main(argv + ["--against", str(out)])
    repeated = json.loads(result.read_text())
    assert all(repeated[f"x/{mode}"]["identical"] for mode in modes)
    output = capsys.readouterr().out
    assert "| phase | x/detected | x/none | x/oracle |" in output
    assert f"identical to {out}: 3/6" in output


@pytest.mark.parametrize(
    "args, option",
    [
        (["--modes", "invalid"], "modes"),
        (["--song", "0"], "--song"),
        (["--scope", "length"], "--calls"),
        (["--modes", "detected,oracle"], "--oracle"),
        (["--calls", "0"], "--calls"),
        (["--calls", "-1"], "--calls"),
    ],
)
def test_invalid_options_fail_before_lifting(args, option, capsys):
    with pytest.raises(SystemExit) as error:
        liftime.main(["missing.sid", *args])
    assert error.value.code == 2
    assert option in capsys.readouterr().err.splitlines()[-1]


def test_repeated_destinations_and_sampler_are_serial(tmp_path, monkeypatch, capsys):
    commands = []

    def sample(cmd, **_):
        commands.append(cmd)
        return types.SimpleNamespace(returncode=2, stderr=b"unavailable")

    def translate(psid, tables, song, calls):
        assert tables is None and song is None and calls == 9
        return psid.decode(), "", {}

    monkeypatch.setattr(liftime, "native_phases", lambda: {})
    monkeypatch.setattr(liftime, "translate", translate)
    monkeypatch.setattr(liftime.subprocess, "run", sample)
    (tmp_path / "a").write_bytes(b"first")
    (tmp_path / "b").write_bytes(b"last")
    liftime.main(
        [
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
    assert (tmp_path / "song/detected/gen.c").read_text() == "last"
    assert len(commands) == 2
    assert all(cmd[-4:] == ["--workers", "1", "--calls", "9"] for cmd in commands)
    messages = capsys.readouterr()
    assert "running lifts serially" in messages.err
    assert "py-spy exited 2: unavailable" in messages.out

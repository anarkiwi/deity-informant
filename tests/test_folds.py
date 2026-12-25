"""Fold attribution (docs/folds.md) on routines of copies the song set covers unequally."""

# pylint: disable=import-error,unbalanced-tuple-unpacking,protected-access

import json
import types

from importlib.metadata import version

import numpy as np
import pytest

import folds as tool
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_certified import COUNTERS, VOICES, proof, started
from awhbitahl import synth
from deity_informant import cgen
from deity_informant.cgen import folds, infojson


def voices(prefix, tmp_path):
    """``(labels, a, b)``: :data:`VOICES`' info.json paths lifted with the song set's facts
    alone (``a``) and joined with play's synthetic facts (``b``)."""
    img, labels, loaded = T.assemble(VOICES)
    facts = proof(img, labels, ("entry",))
    syn = synth.synth([bytes(img)], labels["entry"], [T.W.IO], facts, quiet=True)
    ents = [(labels["entry"], "entry")]
    out = []
    for n, kw in (("a", {"proof": facts}), ("b", {"proof": facts, "synthetic": syn})):
        path = tmp_path / f"{n}.json"
        cgen.translate(img, ents, [T.W.IO], (), loaded=loaded, prefix=prefix, info_path=path, **kw)
        out.append(path)
    return labels, *out


def voice_class(path, labels):
    """The record of :data:`VOICES`' three voices in the info.json at ``path``."""
    want = [labels[f"v{k}"] for k in range(3)]
    return next(r for r in tool.load(path) if r["class"] == want)


def test_song_facts_keep_voices_apart_by_the_one_voice_that_counts(prefix, tmp_path):
    """With the song set's facts alone the voices do not fold: the first voice alone runs its
    count, and the record says so, from the song."""
    labels, a, _ = voices(prefix, tmp_path)
    rec = voice_class(a, labels)
    assert not rec["folded"] and rec["function"] is None
    first = rec["copies"][0]
    assert labels["i0"] in first["only"]["executed"]
    ran = next(f for f in first["facts"] if f["element"] == {"pc": labels["i0"]})
    assert ran["origin"] == "song"
    assert f"copy ${labels['v0']:04X} runs ${labels['i0']:04X}, by song" in rec["why"]


#: Synthesis closing the voices' sides (awhbitahl 0.8.0).
CLOSES = tuple(map(int, version("awhbitahl").split(".")[:2])) >= (0, 8)


@pytest.mark.skipif(not CLOSES, reason="awhbitahl's synthesis before 0.8.0 leaves the sides open")
def test_synthetic_facts_fold_voices_and_the_diff_names_each_voices_run(prefix, tmp_path, capsys):
    """Joined with the synthetic facts the voices fold; the diff from the song-only lift names
    the change and, per voice, the side a synthetic run closed."""
    labels, a, b = voices(prefix, tmp_path)
    rec = voice_class(b, labels)
    assert rec["folded"] and rec["function"] and "why" not in rec
    assert tool.main([str(a), str(b), "--json"]) == 1
    got = json.loads(capsys.readouterr().out)
    (change,) = [c for c in got["folds"] if c["class"] == rec["class"]]
    assert (change["from"], change["to"]) == ("apart", "folded")
    for k, c in enumerate(change["copies"]):
        (f,) = [f for f in c["facts"] if f["kind"] == "side"]
        assert f["origin"] == "synthetic" and f["source"] == "0"
        assert f["element"]["side"][0] == labels[f"i{k}"] - 2
        assert f["element"]["outcome"] == "closed"
    assert tool.main([str(b), str(b)]) == 0
    assert capsys.readouterr().out == ""


def test_copies_covered_three_ways_name_each_copys_side(prefix, tmp_path, capsys):
    """:data:`COUNTERS`' copies stay apart: the record names the pair the search failed on,
    and per copy the side it differs by: closed by a synthetic run, or proven unreachable."""
    img, labels, loaded = T.assemble(COUNTERS)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    syn = synth.synth(states, labels["play"], [T.W.IO], facts, quiet=True)
    kw = {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix, "proof": facts}
    path = tmp_path / "info.json"
    cgen.translate(img, ents, [T.W.IO], (), header="t.h", synthetic=syn, info_path=path, **kw)
    (rec,) = [r for r in tool.load(path) if r["class"] == [labels[f"v{k}"] for k in range(3)]]
    assert not rec["folded"] and rec["rule"] == "pairs"
    assert rec["pair"]["rule"] in folds.RULES
    sides = {
        f["element"]["side"][0]: (f["element"]["outcome"], f["origin"])
        for c in rec["copies"]
        for f in c["facts"]
        if f["kind"] == "side"
    }
    assert sides[labels["b1"]] == ("closed", "synthetic")
    assert sides[labels["b2"]] == ("unreachable", "synthetic")
    assert tool.main([str(path)]) == 0
    assert rec["why"] in capsys.readouterr().out


def test_copies_compare_only_what_lies_in_them():
    """A copy's run starts and taken edges are matched by merged instruction, else by offset
    within its span; what the joined facts hold outside every copy counts for none."""
    paths = types.SimpleNamespace(
        executed={0x1000, 0x1002, 0x1010, 0x1012, 0x1014, 0x2000},
        edges={(0x1000, 0x1002), (0x1010, 0x1012), (0x1012, 0x1014), (0x2000, 0x1000)},
    )
    nodes = [[0x1000, 0x1010], [0x1002, 0x1012]]
    cmp = folds._Copies(
        [0x1000, 0x1010], nodes, folds._Paths(paths), {0x1012: [(0x1014, "closed")]}
    )
    assert cmp.only(0) == {"executed": [], "edges": [], "sides": []}
    assert cmp.only(1) == {
        "executed": [0x1014],
        "edges": [[0x1012, 0x1014]],
        "sides": [{"side": [0x1012, 0x1014], "outcome": "closed"}],
    }
    assert cmp.key(0, 0x2000) is None and cmp.key(1, 0x1014) == ("off", 4)


def test_diff_names_sets_of_copies_gone_or_new():
    """A set of copies one lift considered and the other did not is absent there."""
    rec = {"class": [1, 2, 3], "folded": True, "rule": "folded", "copies": []}
    assert folds.diff([rec], []) == [
        {
            "class": [1, 2, 3],
            "from": "folded",
            "to": "absent",
            "rule": {"a": "folded", "b": None},
            "why": {"a": None, "b": None},
            "copies": [],
        }
    ]
    assert folds.diff([], [dict(rec, folded=False, rule="walk")])[0]["from"] == "absent"


def test_the_tool_refuses_what_it_cannot_read(tmp_path, capsys):
    """Three lifts, or a file with no fold records, exit 2."""
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert tool.main([str(bad)]) == tool.USAGE
    assert tool.main([str(bad)] * 3) == tool.USAGE
    capsys.readouterr()


@pytest.mark.parametrize(
    "value, want",
    [
        ({(1, 2): {3, 1}}, {"1,2": [1, 3]}),
        (np.arange(2, dtype=np.uint8), [0, 1]),
        ({frozenset({(1, 2), "a"})}, [[[1, 2], "a"]]),
        (np.int64(7), 7),
        (object, str(object)),
    ],
)
def test_info_json_holds_any_value_of_info(value, want):
    """Sets and tuples become lists, keys strings, arrays lists, other objects their text."""
    got = infojson.plain(value)
    assert got == want or sorted(map(json.dumps, got[0])) == sorted(map(json.dumps, want[0]))
    json.dumps(got)

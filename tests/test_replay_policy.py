"""Validate bounded refinement against executable programs and per-site losses."""

import json
from dataclasses import replace

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import replay_policy as rp, selection
from deity_informant.smc.playroutine import cases


@pytest.mark.usefixtures("prefix")
def test_checked_study(tmp_path):
    programs = list(cases())
    out = tmp_path / "study"
    result = rp.study(out, programs[:2], programs[2:3])
    dev = json.loads((out / "development.json").read_text())
    assert dev["plan"]["selected"]["Fixed"] == "on"
    assert dev["rejections"] and "holdout" not in dev
    assert result["holdout"]["offsets"]["reference"]["plays"] == 16
    assert selection.enabled.get() is None
    assert not result["accepted"]
    assert "raw_sites" in result["holdout"]["offsets"]["losses"]


def test_split(tmp_path):
    first = next(cases())
    with pytest.raises(ValueError, match="disjoint"):
        rp.study(tmp_path, [first], [first])
    with pytest.raises(ValueError, match="duplicate"):
        rp.study(tmp_path, [first], [replace(first, name="copy")])


def test_losses(monkeypatch):
    baseline = {
        **dict.fromkeys(rp.OBJECTIVES, 0),
        "unresolved_pcs": [2],
        "raw_pcs": [],
        "updates": {"10": "cursor"},
    }
    changed = {**baseline, "block_visits": 1, "updates": {"11": "cursor"}, "unresolved_pcs": [3]}
    monkeypatch.setattr(rp, "measure", lambda *_: (changed, {}))
    assert set(rp.compare(None, None, baseline)[1]) == {"block_visits", "updates", "sites"}

    def reject(*_):
        raise AssertionError("bad replay")

    monkeypatch.setattr(rp, "measure", reject)
    assert rp.compare(None, None, baseline) == ({"error": "bad replay"}, ["replay"])


@pytest.mark.usefixtures("prefix")
def test_checkpoint_and_budget(tmp_path):
    programs = list(cases())
    _, record = rp.measure(programs[2], None)
    checkpoint = tmp_path / "indexed.json"
    checkpoint.write_text(json.dumps(record))
    study = rp.study(
        tmp_path / "limited", programs[:1], programs[1:2], budget=1, checkpoints=[checkpoint]
    )
    assert "plan" not in study and "holdout" not in study
    assert study["checkpoints"] == [record["digest"]]
    assert len(study["rejections"]) == 1
    plan = rp.train(programs[:1], budget=8, paths=[checkpoint])
    assert plan["plan"]["selected"]["Indexed"] == "on"


def test_refine_on_replay_loss(monkeypatch):
    program = next(cases())
    monkeypatch.setattr(
        rp, "_baseline", lambda _: ({program.name: {}}, {frozenset(["access", "consumer"])})
    )

    def replay(_, rules, reference):
        assert not reference
        return {}, [] if len(rules) == 2 else ["sites"]

    monkeypatch.setattr(rp, "compare", replay)
    state = rp.train([program], budget=4)
    assert state["plan"]["cost"] == [2]
    assert len(state["trials"]) == 3
    assert {row["case"] for row in state["rejections"] if "case" in row} == {program.name}

"""Feedback, reduction and unchanged replay of measured witnesses."""

import json

import pytest

from deity_informant.smc import corpus, selection
from deity_informant.smc.playroutine import Case, cases


def test_feedback():
    pool = selection.candidates(42)
    assert pool == selection.candidates(42)
    assert len({c.name for c in pool}) == len(pool)
    assert (
        selection.prioritize(pool, {"write/operand+ram/absx/multi-address", "smc/operand"}).name
        == "indexed_patch"
    )
    assert all(selection.size(c) > 0 for c in pool)


def test_cover():
    small, big, *_ = cases()
    first = (small, {"signatures": ["a"]})
    other = (big, {"signatures": ["a"]})
    assert selection.cover([other, first], {"a"}) == [first]
    assert selection.cover([first, (big, {"signatures": ["a", "b"]})], {"a", "b"})[0][0] == big


def test_reductions_and_deltas(tmp_path, monkeypatch):
    source = "init: RTS\nplay: LDA #0\nSTA $D400\nSTA $D401\nSTA $D402\nRTS\nend:\n"
    case = Case("target", source, ("wanted",), 16)
    unused = Case("unused", source, ("other",), 16)
    monkeypatch.setattr(selection, "candidates", lambda _: [unused, case])
    cost = 10

    def observe(c):
        sigs = []
        if c.name == "target":
            if "STA $D400" in c.source:
                sigs.append("wanted")
            if "STA $D402" in c.source:
                sigs.append("smc/operand")
        return {"signatures": sigs, "metrics": {"text_bytes": cost}}

    monkeypatch.setattr(corpus, "exercise", observe)
    target = tmp_path / "target.json"
    out = tmp_path / "suite.json"
    target.write_text(json.dumps({"signatures": ["wanted"]}))
    assert (
        corpus.main(
            [
                "--workers",
                "1",
                "--target",
                str(target),
                "--adaptive",
                "2",
                "--minimize",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    data = json.loads(out.read_text())
    assert data["attempted"] == 9 and data["reductions"] > 0
    assert data["history"][-1] == {
        "name": "target",
        "matched": ["wanted"],
        "source_bytes": selection.size(case),
    }
    (row,) = data["retained"]
    assert row["case"]["source"] == source.replace("STA $D401\n", "")
    assert data["signatures"] == ["smc/operand", "wanted"]
    cost = 12
    replay = tmp_path / "checked.json"
    assert corpus.main(["--workers", "1", "--replay", str(out), "--out", str(replay)]) == 0
    assert json.loads(replay.read_text())["deltas"] == {"target": {"text_bytes": 2}}


@pytest.mark.parametrize(
    "args", [["--adaptive", "-1"], ["--minimize"], ["--replay", "file", "--adaptive", "1"]]
)
def test_invalid_options(args):
    with pytest.raises(SystemExit):
        corpus.main([*args, "--out", "unused"])

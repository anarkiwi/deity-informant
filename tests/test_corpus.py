"""Storage evidence and regression corpus selection."""

import json
from types import SimpleNamespace

from deity_informant.cgen.fields import Fields
from deity_informant.cgen import inventory
from deity_informant.smc import corpus


def test_select_and_replay(tmp_path, monkeypatch):
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"inventory": {"signatures": ["first", "absent"]}}))
    out = tmp_path / "suite.json"

    def observe(case):
        if case.name == "array":
            raise ValueError("assembly")
        return {"signatures": ["first" if case.name == "timer" else "second"]}

    monkeypatch.setattr(corpus, "exercise", observe)
    assert corpus.main(["--target", str(target), "--out", str(out), "--rounds", "2"]) == 1
    saved = json.loads(out.read_text())
    assert saved["attempted"] == 10
    assert saved["matched"] == ["first"] and saved["missing"] == ["absent"]
    assert [x["case"]["name"] for x in saved["retained"]] == ["timer", "offsets"]
    assert saved["failed"][0]["case"]["name"] == "array"
    monkeypatch.setattr(corpus, "exercise", lambda case: {"signatures": ["second"]})
    replay = tmp_path / "replay.json"
    assert corpus.main(["--replay", str(out), "--out", str(replay)]) == 1
    result = json.loads(replay.read_text())
    assert result["attempted"] == 3
    assert result["failed"][0]["missing"] == ["first"]


def test_discontiguous_fields():
    mod = SimpleNamespace(
        state=SimpleNamespace(scalars=[], structs=[([10, 20], [1])]),
        field_name=lambda s, d: "field",
        frame=set(),
        regfile=[],
        result_types={},
    )
    moves = {"cells": {}, "words": {10: {"role": "cursor", "high": 11}}, "elements": {}}
    paths = SimpleNamespace(scratch={11}, accesses={})
    program = SimpleNamespace(proof=paths)
    info = {"state_moves": moves, "state": {"smc_operands": {"unlifted": 1}}}
    mod.hw_names = {}
    mod.access_aliases = {}
    text = SimpleNamespace(parts=[], helpers=set(), fields=Fields.plan(mod))
    rows = {
        "B": {
            "kind": "block",
            "address": 9,
            "bytes": 2,
            "mutable": True,
            "backing": "B",
            "runs": [[9, 10], [21, 22]],
        },
        "view": {"kind": "object", "address": 21, "bytes": 1, "mutable": True, "backing": "B"},
    }
    result = inventory.report(mod, text, {None: ("", None, rows)}, info, program)
    layout = result["layouts"][0]
    assert layout["mutable_bytes"] == 4 and layout["mutable_globals"] == 2
    assert rows["field"]["roles"] == ["cursor"] and rows["field"]["lifetime"] == "mixed"
    assert rows["B"]["roles"] == [] and rows["B"]["views"] == ["view"]
    assert "operand/unlifted" in result["signatures"]

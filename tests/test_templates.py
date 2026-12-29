"""State families preserve typed moves, operand identity and guards."""

from deity_informant.cgen import templates


def _step(a, k, guard):
    return {
        "role": "counter",
        "steps": [k],
        "moves": [{"seq": a, "step": k, "when": [[[{"cell": guard}, "!=", k]]]}],
    }


def test_guarded_parameters():
    cells = {10: _step(10, 1, 10), 20: _step(20, 2, 20), 30: _step(30, 3, 10)}
    result = templates.discover({"cells": cells})
    own, other = result["families"][0], result["families"][1]
    assert own["members"] == [10, 20]
    assert other["members"] == [30]
    assert own["moves"][0]["step"] != own["moves"][0]["when"][0][0][2]
    for a, values in zip(own["members"], own["bindings"], strict=True):
        assert templates.instantiate(own["moves"], values) == cells[a]["moves"]
    assert result["components"][0]["outputs"] == [30]


def test_words_and_unknowns():
    updates = {
        "words": {10: dict(_step(10, 2, 10), high=14)},
        "cells": {
            20: {"role": "latch", "loads": True, "moves": [{"load": {"source": [14, 99]}}]},
            30: {"role": "predicate"},
        },
    }
    result = templates.discover(updates)
    assert result["unresolved"] == [20, 30]
    assert result["families"][0]["bits"] == 16
    assert result["components"][1]["inputs"] == [10, 99]

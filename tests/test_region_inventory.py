"""Region access metrics follow the emitted C expressions."""

import json
from types import SimpleNamespace

import pytest
from pycparser import CParser

from deity_informant.cgen import accessplan, cnodes as cn, inventory, replay_policy
from deity_informant.smc.metrics import recovery


def test_final_region_uses():
    code = """
    void play(int i) {
        R0[i] = R0[0x10u] + B0[i] + R10[3];
        phase = levels[R0[0]];
    }
    int helper(void) { return levels[2] + phase; }
    int read(void) { return R0[0] + word_at(R0, 3); }
    """
    parts = [SimpleNamespace(node=node) for node in CParser().parse(code).ext]
    aliases = {
        "phase": {"region": "R0", "offset": 1, "role": "counter", "indexed": False},
        "levels": {"region": "R0", "offset": 4, "role": "latch", "indexed": True},
    }
    mod = SimpleNamespace(
        state=SimpleNamespace(scalars=[]),
        frame={},
        regfile=[],
        result_types={},
        hw_names={},
        access_aliases=aliases,
    )
    fields = SimpleNamespace(arrays={}, backing=None)
    text = SimpleNamespace(parts=parts, fields=fields, helpers=[])
    rows = {
        "R0": {"kind": "region", "backing": "R0", "mutable": True, "address": 4096, "bytes": 32},
        "B0": {"kind": "block", "backing": "B0", "mutable": True, "address": 8192, "bytes": 32},
    }
    info = {"state_moves": {}, "state": {"smc_operands": {"unlifted": 0}}}
    report = inventory.report(
        mod, text, {None: ("", None, rows)}, info, SimpleNamespace(proof=None)
    )
    uses = json.loads(json.dumps(report["region_uses"]))
    assert [(u["function"], u["name"], u["index"]) for u in uses] == [
        ("play", "R0", None),
        ("play", "R0", 16),
        ("play", "phase", None),
        ("play", "levels", None),
        ("play", "R0", 0),
        ("helper", "levels", 2),
        ("helper", "phase", None),
        ("read", "R0", 0),
        ("read", "R0", None),
    ]
    assert all(u["raw"] == (u["name"] == "R0") for u in uses)
    assert uses[2]["offset"] == 1 and uses[3]["indexed"]
    assert rows["R0"]["functions"] == ["helper", "play", "read"]
    assert recovery(report)["raw_region_uses"] == 5
    assert replay_policy.OBJECTIVES["raw_region_uses"] == "min"


def test_certified_spans():
    program = CParser().parse("void play(int i) { R0[i] = word_at(R0, 2); }")
    stmt = program.ext[0].body.block_items[0]
    cn.prov(stmt.lvalue.name).access = ((1, 2), True)
    cn.prov(stmt.rvalue).halves = (cn.ident("R0"), cn.ident("R0"))
    updates = {"words": {102: {"high": 103, "role": "cursor"}}, "cells": {}, "elements": {}}
    mod = SimpleNamespace(
        proof=True,
        uses=SimpleNamespace(regions={0}),
        mem=SimpleNamespace(regions=[(100, 4)]),
        transitions=updates,
        access_roles={103: {"role": "counter"}},
        hw_names={"cursor_span0": 0},
        access_aliases={},
        own_accesses=lambda pc, write: {101 + pc} if write else set(),
    )
    accessplan.bind(mod, program.ext)
    assert not mod.access_aliases
    mod.access_roles.clear()
    accessplan.bind(mod, program.ext)
    stmt = program.ext[0].body.block_items[0]
    assert stmt.lvalue.name.name == stmt.rvalue.args.exprs[0].name == "cursor_span1"
    assert stmt.lvalue.subscript.op == "-" and stmt.rvalue.args.exprs[1].value == "0"
    alias = mod.access_aliases["cursor_span1"]
    checkpoint = {
        "aliases": mod.access_aliases,
        "updates": updates | {"accesses": {}},
        "region_uses": [dict(alias, name="cursor_span1", raw=False)],
    }
    objects = {"R0": {"kind": "region", "address": 100, "bytes": 4}}
    accessplan.verify(checkpoint, objects)
    objects["R0"]["address"] += 1
    with pytest.raises(ValueError, match="invalid region alias"):
        accessplan.verify(checkpoint, objects)
    checkpoint["region_uses"][0]["role"] = "counter"
    with pytest.raises(ValueError, match="unplanned region alias"):
        accessplan.verify(checkpoint, objects)

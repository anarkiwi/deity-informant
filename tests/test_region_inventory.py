"""Region access metrics follow the emitted C expressions."""

import json
from types import SimpleNamespace

import pytest
from pycparser import CParser

from deity_informant.cgen import accessplan, cnodes as cn, inventory, replay_policy, study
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
    write, scalar = parts[0].node.body.block_items
    cn.prov(write.lvalue.name).rejection = "mixed_roles"
    store = cn.Origin((76, 81), True, (4096, 4100), frozenset({4096}), "counter", "data")
    read = cn.Origin((72,), False, (4096, 4100), frozenset({4096}), "counter", "data")
    cn.prov(scalar.lvalue).origin = store
    cn.prov(scalar.lvalue).companions = (read,)
    word = parts[2].node.body.block_items[0].expr.right
    low, high = cn.ident("R0"), cn.ident("R0")
    cn.prov(word).halves = (low, high)
    cn.prov(low).origin = read
    cn.prov(high).origin = cn.Origin(
        (73,), False, (4100, 4100), frozenset({4100}), "counter", "data"
    )
    cn.prov(low).rejection = "mixed_roles"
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
    assert [u["rejection"] for u in uses if u["raw"]] == [
        "mixed_roles",
        "unmarked",
        "unmarked",
        "unmarked",
        "mixed_roles",
    ]
    assert uses[2]["origins"][0] == {
        "pcs": [76, 81],
        "write": True,
        "slot": "data",
        "role": "counter",
        "interval": [4096, 4100],
    }
    assert uses[2]["origins"][1] == uses[-1]["origins"][0]
    assert [o["pcs"] for o in uses[-1]["origins"]] == [[72], [73]]
    assert "region/rejected/mixed_roles" in report["signatures"]
    values = recovery(report)
    assert values["raw_region_uses"] == 5
    assert values["raw_region_rejected_mixed_roles"] == 2
    assert values["raw_region_rejected_unmarked"] == 3
    assert replay_policy.OBJECTIVES["raw_region_uses"] == study.RECOVERY["raw_region_uses"] == "min"


def test_certified_spans():
    program = CParser().parse("void play(int i) { R0[i] = word_at(R0, 2); }")
    stmt = program.ext[0].body.block_items[0]
    cn.prov(stmt.lvalue.name).origin = cn.Origin(
        (1, 2), True, (102, 103), frozenset({102, 103}), "", "data"
    )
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


def test_role_depends_on_access():
    program = CParser().parse("void play(int i) { R0[i] = data_at(R0, i); }")
    store = program.ext[0].body.block_items[0]
    write, read = store.lvalue.name, store.rvalue.args.exprs[0]
    cn.prov(store.rvalue).halves = (read,)
    for pc, base, role in ((42, write, "parameter_store"), (48, read, "io_data")):
        cn.prov(base).origin = cn.Origin(
            (pc,), base is write, (100, 101), frozenset({100, 101}), role, "data"
        )
    updates = {
        "words": {},
        "cells": {100: {"role": "cursor"}, 101: {"role": "latch"}},
        "elements": {},
    }
    mod = SimpleNamespace(
        proof=True,
        uses=SimpleNamespace(regions={0}),
        mem=SimpleNamespace(regions=[(100, 2)]),
        transitions=updates,
        access_roles={},
        hw_names={},
        access_aliases={},
    )
    accessplan.bind(mod, program.ext)
    store = program.ext[0].body.block_items[0]
    assert store.lvalue.name.name == "parameter_store_span0"
    assert store.rvalue.args.exprs[0].name == "io_data_span0"
    assert store.rvalue.coord.halves[0].coord.origin.pcs == (48,)
    assert set(accessplan.definitions(mod.access_aliases)) == {
        "#define io_data_span0 (R0)",
        "#define io_data_span0_ORG R0_ORG",
        "#define parameter_store_span0 (R0)",
    }
    uses = [
        {"name": name, "raw": False, **alias, "origins": [{"role": alias["role"]}]}
        for name, alias in mod.access_aliases.items()
    ]
    checkpoint = {
        "aliases": mod.access_aliases,
        "updates": updates | {"accesses": {}},
        "region_uses": uses,
    }
    objects = {"R0": {"kind": "region", "address": 100, "bytes": 2}}
    accessplan.verify(checkpoint, objects)
    uses[0]["origins"] = []
    with pytest.raises(ValueError, match="unsupported operation role"):
        accessplan.verify(checkpoint, objects)


def test_relocated_subscript_uses_the_view_origin():
    program = CParser().parse("void play(void) { use(R0[0xCC43 - R0_ORG]); }")
    sub = program.ext[0].body.block_items[0].args.exprs[0]
    cn.prov(sub.name).origin = cn.Origin(
        (42,), False, (0xCC43, 0xCC43), frozenset(), "io_data", "data"
    )
    mod = SimpleNamespace(
        proof=True,
        uses=SimpleNamespace(regions={0}),
        mem=SimpleNamespace(regions=[(0xCC00, 256)]),
        transitions={"cells": {0xCC43: {"role": "latch"}}, "words": {}, "elements": {}},
        access_roles={},
        hw_names={},
        access_aliases={},
    )
    accessplan.bind(mod, program.ext)
    sub = program.ext[0].body.block_items[0].args.exprs[0]
    assert sub.name.name == "latch_span0"
    assert sub.subscript.right.name == "latch_span0_ORG"
    assert sub.subscript.left.value == "0xCC43"
    assert mod.access_aliases["latch_span0"]["offset"] == 0
    assert "#define latch_span0_ORG R0_ORG" in accessplan.definitions(mod.access_aliases)

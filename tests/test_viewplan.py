"""Shared storage roles and protected planner search."""

from types import SimpleNamespace

import pytest
import test_cgen as cgen
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.devices import Model, Named

from deity_informant.cgen import policy, viewplan, planner, selection


def test_store_relations():
    f = SimpleNamespace(
        name="entry",
        mod=SimpleNamespace(copies_of=lambda name, pc: [pc, pc + 10]),
        split=lambda _: (12, "offset"),
        address=lambda op: op.args[-1],
        defs={"offset": SimpleNamespace(name="arith.extui", args=["x"])},
        const_of=lambda x: 0 if x == "zero" else None,
    )

    def relation(value):
        return viewplan.store(f, SimpleNamespace(pc=4, args=[value, "addr"]), 12)

    assert relation("x") == viewplan.Store((4, 14), 12, "index_copy")
    assert relation("zero").update == "clear"
    assert relation("other").update is None


def test_shared_alias():
    site = viewplan.Store((12,), 10, "clear")
    mod = SimpleNamespace(
        element_cells={},
        calls_do={},
        field_roles={},
        access_roles={
            11: {"role": "predicate", "feeds": ["predicate"]},
            12: {"role": "predicate_store_data", "feeds": ["predicate", "store_data"]},
        },
        store_anchors={10: {11, 12}},
        view_stores={10: [site]},
    )
    assert selection.single(mod, 10)["choices"] == {
        "consumer": "predicate_array",
        "update": "clear_view",
        "fallback": "array",
    }
    del mod.access_roles[12]
    assert selection.single(mod, 10)["rule"] == "update"
    mod.view_stores[10].append(viewplan.Store((14,), 10, None))
    assert selection.single(mod, 10)["rule"] == "fallback"
    assert selection.single(mod, 60)["reason"] == "unknown store targets"


def test_exact_cover():
    assert policy.minimum(map(frozenset, ["ab", "bc", "abc", ""])) == ["b"]
    rows = [(("store", 1), frozenset(x)) for x in ("a", "b")]
    assert policy.missing(rows, {"a"}) == [("store", 1)]


def test_policy(prefix, tmp_path, capsys):
    image, labels, loaded = cgen.assemble("""
entry: LDA $D418
       STA $D418
       RTS
end:
""")
    with planner.capture() as records:
        cgen.cgen.translate(
            image,
            [(labels["entry"], "entry")],
            [(0xD400, 0xD420)],
            loaded=loaded,
            prefix=prefix,
            header="t.h",
            devices=Model({}, names=lambda a: Named("VOL", None, a)),
        )
    record = records[0]
    path = tmp_path / "case.json"
    path.write_bytes(planner.encode(record))
    policy.main([str(tmp_path / "result"), str(path)])
    assert "Fixed" in capsys.readouterr().out
    with pytest.raises(ValueError, match="no supported"):
        policy.study([], tmp_path / "empty")


def test_ambiguous_probes():
    record = {
        "digest": "case",
        "views": [
            {"targets": [1], "anchor": 1, "stores": [], "rule": r} for r in ("state", "field")
        ],
    }
    result = policy.discover_facts(dict(policy.observations(record)))
    assert result["ambiguous"] == [["case/0", "case/1"]]
    assert not result["rules"]

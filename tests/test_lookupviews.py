"""Read-only footprints and displaced column proofs in generated C."""

from types import SimpleNamespace

import numpy as np
import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import query, text

from deity_informant.cgen import cnodes as cn, fixedviews, reader, semantic, stateviews

TYPES = "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"


def _module(writes=()):
    return SimpleNamespace(
        proof=SimpleNamespace(accesses={(42, True): writes}),
        mem=SimpleNamespace(vol=np.zeros(65536, dtype=bool)),
        dobjs={},
        own_accesses=lambda pc, write: (),
    )


def _lookup(targets, writes=(), volatile=False, overlap=False):
    module = _module(writes)
    if volatile:
        module.mem.vol[104] = True
    fn = CParser().parse(TYPES + """
        int play(uint8_t i, uint8_t j) {
            return data_at(a, base + i) + data_at(b, other + j);
        }
    """).ext[-1]
    for call in query.calls(fn.body):
        obj, address = query.arguments(call)
        cn.prov(address.left).word_kind = "fixed"
        cn.prov(obj).origin = cn.Origin(
            (1,), False, (100, 120), frozenset(targets[obj.name]), "", "data"
        )
    spans = dict.fromkeys(("R", "a", "b"), (99, 120))
    aliases = dict.fromkeys(("a", "b"), {"region": "R"})
    bases = {"base": 100, "other": 101 if overlap else 100}
    lanes, arrays = fixedviews.bind([fn], bases, spans, aliases, module=module)
    (out,), rows = semantic.recover([fn], {"play"}, lanes=lanes, arrays=arrays)
    return text(out), rows["tables"]


@pytest.mark.parametrize("middle", [104, 105])
def test_lookup_footprint_across_aliases(middle):
    code, rows = _lookup({"a": [103, middle], "b": [106, 105]})
    assert "lookup_at(a, base, i)" in code and "lookup_at(b, other, j)" in code
    assert all(row["kind"] == "fixed" for row in rows)
    descriptor = {"region": "R", "offset": 4, "first_index": 3, "length": 4, "kind": "lookup"}
    if middle == 105:
        descriptor["indices"] = [3, 5, 6]
    assert [row["storage"] for row in rows] == [descriptor, descriptor]
    expanded = reader.Lift(code, {"words": {}}).bytewise
    assert "lookup_at" not in expanded and "a_ORG" in expanded and "b_ORG" in expanded


@pytest.mark.parametrize(
    "targets,options",
    [
        (([104], [104]), {}),
        (([103, 104], []), {}),
        (([103, 104], [104, 105]), {"overlap": True}),
        (([103, 104], [105]), {"volatile": True}),
        (([103, 104], [106]), {"writes": [104]}),
        (([99, 100], [101]), {}),
        (([103, 104], [120]), {}),
    ],
)
def test_lookup_requires_a_unique_bounded_read_set(targets, options):
    code, rows = _lookup(dict(zip(("a", "b"), targets)), **options)
    assert code.count("indexed_at(") == 2
    assert all("storage" not in row for row in rows)


def _columns(
    low="i - 1", high="i", between="", targets=((100, 101), (201, 202)), helper="direct", base=200
):
    module = _module()
    module.dobjs = {100: ("a", 0, ()), base: ("b", 1, ())}
    module.own_accesses = lambda pc, write: targets[pc - 1]
    join = "return ((uint16_t)hi << 8) | lo;"
    first = f"uint8_t lo = a[{low}]; {between}"
    second = f"uint8_t hi = b[{high}];"
    function = ""
    if helper == "arguments":
        function = f"static uint16_t join(uint8_t lo,uint8_t hi){{{join}}}"
        join = "return join(lo,hi);"
    elif helper == "field":
        function = f"static uint16_t join(uint8_t i,uint8_t hi){{{first}{join}}}"
        first = ""
        join = "return join(i,hi);"
    nodes = (
        CParser()
        .parse(TYPES + function + f"uint16_t play(uint8_t i,uint8_t j) {{{first}{second}{join}}}")
        .ext
    )
    for fn in nodes[-2:]:
        for ref in query.walk(fn):
            if isinstance(ref, c.ArrayRef):
                cn.prov(ref.name).access = ((1 if ref.name.name == "a" else 2,), False)
    lanes, arrays = fixedviews.bind(nodes, {}, {}, module=module)
    out, rows = semantic.recover(nodes, {"play"}, lanes=lanes, arrays=arrays)
    return "".join(map(text, out)), rows["words"][0]


@pytest.mark.parametrize("helper", ["direct", "arguments", "field"])
@pytest.mark.parametrize("low", ["i - 1", "(uint16_t)(i - 1)", "(uint8_t)(i - 1)"])
def test_displaced_columns_keep_original_subscripts(helper, low):
    code, row = _columns(low=low, helper=helper)
    assert row["composition"] == "paired" and (row["low"], row["high"]) == ("a", "b[1]")
    assert "word_join(" in code and "i - 1" in code and "b[i]" in code


@pytest.mark.parametrize(
    "options",
    [
        {"high": "j"},
        {"between": "++i;"},
        {"between": "touch(&i);"},
        {"targets": ((100, 101), (201, 203))},
        {"targets": ((100, 101), ())},
        {"targets": ((100,), (201,))},
        {"low": "(uint8_t)(i - 1)", "targets": ((355, 100), (200, 201))},
        {"low": "(uint16_t)(i - 1)", "targets": ((99, 100), (200, 201))},
        {"low": "i - 256"},
        {"low": "i & 3"},
        {"targets": ((100, 101, 102, 103), (102, 103, 104, 105)), "base": 101},
        {"helper": "field", "targets": ((100, 101), (201, 203))},
    ],
)
def test_columns_require_exact_common_rows(options):
    code, row = _columns(**options)
    assert not row["recovered"] and "word_join(" not in code


def test_column_offset_is_part_of_the_pair_identity():
    _, row = _columns(low="1 + i", high="i", targets=((102, 103), (201, 202)))
    assert (row["low"], row["high"]) == ("a[1]", "b")


def test_two_different_alignments_cannot_merge():
    fn = CParser().parse(TYPES + """
    uint16_t play(uint8_t i, uint8_t j) {
        uint8_t lo,hi;
        if (j) {lo=a[i-1];hi=b[i];}
        else {lo=a[j];hi=b[j];}
        return ((uint16_t)hi << 8) | lo;
    }""").ext[-1]
    module = _module()
    module.dobjs = {100: ("a", 0, ()), 200: ("b", 1, ())}
    module.own_accesses = lambda pc, write: ((100, 101), (201, 202))[pc - 1]
    for ref in query.walk(fn):
        if isinstance(ref, c.ArrayRef):
            cn.prov(ref.name).access = ((1 if ref.name.name == "a" else 2,), False)
    lanes, arrays = fixedviews.bind([fn], {}, {}, module=module)
    _, rows = semantic.recover([fn], {"play"}, lanes=lanes, arrays=arrays)
    assert not rows["words"][0]["recovered"]


@pytest.mark.parametrize(
    "modes,bases,targets,invalid,kind",
    [
        ((False, False), (100, 101), ((102, 103), (103, 104)), False, "shared"),
        ((False, False), (100, 101), ((102, 103), (103, 104)), True, None),
        ((False, False), (100, 100), ((102,), (102,)), False, "cell"),
        ((True, True), (100, 100), ((102,), (104,)), False, "store"),
        ((True, False), (100, 100), ((102,), (104,)), False, "state"),
        ((True, False), (100, 100), ((102,), (104,)), True, None),
    ],
)
def test_certified_views(modes, bases, targets, invalid, kind):
    module = _module()
    module.own_accesses = lambda pc, write: () if invalid and pc == 1 else targets[pc]
    objs = [cn.ident(name) for name in ("a", "b")]
    for pc, obj in enumerate(objs):
        cn.prov(obj).origin = cn.Origin(
            (pc,), modes[pc], (100, 120), frozenset(targets[pc]), "", "data"
        )
    views = stateviews.arrays(
        [(obj, (base, None), None) for obj, base in zip(objs, bases)],
        dict.fromkeys(("a", "b"), {"region": "R"}),
        {"R": (100, 120)},
        set(),
        module,
    )
    if kind is None:
        assert not views
        return
    assert [views[obj]["kind"] for obj in objs] == [kind, kind]
    if kind == "shared":
        assert all(v["shared_offset"] == 2 and v["base_offsets"] == [0, 1] for v in views.values())
    elif kind in ("store", "state"):
        assert views[objs[0]]["indices"] == [2, 4]
    else:
        assert views[objs[0]]["length"] == 1

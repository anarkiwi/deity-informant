"""Byte producer evidence for joins with no storage pair."""

from functools import cache

import pytest
from pycparser import CParser, c_ast as c
from wayward_eagle.c import query

from deity_informant.cgen import cnodes as cn, wordorigins, wordviews

HEADER = "typedef unsigned char uint8_t; typedef unsigned short uint16_t;"
STATE = {"a": {"address": 4, "role": "counter"}, "b": {"address": 9}, "zero": {"value": 0}}


def _classify(body, helper="", entries=("play",), globals_=None, result_types=None):
    nodes = CParser().parse(HEADER + helper + "void play(uint8_t i) {" + body + "}").ext
    for fn in nodes:
        for node in query.walk(fn):
            if isinstance(node, c.ArrayRef) and node.name.name in {"L", "H"}:
                cn.prov(node.name).access = ((100 if node.name.name == "L" else 101,), False)
    analyse = cache(wordviews._analyse)
    origins = wordorigins.Origins(
        nodes, entries, analyse, STATE if globals_ is None else globals_, result_types
    )
    return next(
        origins.classify(fn, i, *args)
        for fn in nodes
        if isinstance(fn, c.FuncDef)
        for i, args in analyse(fn)[3]["compose"]
    )


def test_internal_callers():
    helper = """
    static void pair(uint8_t x, uint8_t y) { compose(x,y); }
    static void forward(uint8_t x, uint8_t y) { pair(x,y); }
    """
    kind, evidence = _classify("forward(L[i],H[i]); pair(L[i],zero);", helper)
    assert kind == "selected_high"
    assert {x["function"] for x in evidence["low"]} == {"play"}
    assert [x["pcs"] for x in evidence["low"]] == [[100], [100]]
    assert {x["expression"] for x in evidence["high"]} == {"H[i]", "zero"}
    assert len(evidence["calls"]) == 3


@pytest.mark.parametrize(
    "body,operators",
    [
        (
            """
        uint16_t delta = i - a;
        uint8_t x = delta, y = delta >> 8;
        while(i--) {
            uint16_t next = ((y << 8) | x) >> 1;
            x = next;
            y = next >> 8;
        }
        pair(x,y);
    """,
            {"-", ">>"},
        ),
        (
            """
        uint8_t x,y;
        switch (i) {
        case 1: x = i+1; y = i>>1; break;
        case 2: x = i-1; y = i>>2; break;
        default: trap(1); break;
        }
        pair(x,y);
    """,
            {"+", "-"},
        ),
    ],
)
def test_arithmetic_parameters(body, operators):
    kind, evidence = _classify(body, "static void pair(uint8_t x,uint8_t y){ compose(x,y); }")
    assert kind == "arithmetic"
    assert {x["operator"] for x in evidence["low"]} == operators


def test_state_identity_is_physical():
    kind, evidence = _classify("uint8_t x = a; compose(x,b);")
    assert kind == "state_bytes"
    assert evidence["low"][0]["address"] == 4
    assert evidence["low"][0]["role"] == "counter"
    assert evidence["high"][0]["address"] == 9


@pytest.mark.parametrize(
    "body, kind",
    [
        ("uint8_t x=i&240, y=i&15; compose(x,y);", "packed_bits"),
        ("uint8_t x=L[i], y=H[i]; if(a) { x=i+1; y=i>>2; } compose(x,y);", "loaded_or_updated"),
        ("uint8_t x=L[i]; compose(x,H[i+1]);", "indexed_bytes"),
        ("uint8_t x=i ? H[i] : 0; compose(L[i],x);", "selected_high"),
        ("uint8_t x=0; if(i) x=i<b; compose(1,x);", "selected_high"),
    ],
)
def test_concrete_producers(body, kind):
    assert _classify(body)[0] == kind


@pytest.mark.parametrize(
    "body",
    [
        "uint8_t x; if (i) x = a; compose(x,b);",
        "uint8_t x=a; if(i) ++x; compose(x,b);",
        "uint8_t x=a; touch(&x); compose(x,b);",
        "uint8_t a=i; compose(a,b);",
        "uint8_t x=L[i]; compose(x, unmarked[i]);",
        "uint8_t x=i ? H[i] : mystery(); compose(L[i],x);",
        "uint8_t x=i&240; compose(x,i);",
        "uint8_t x=a; x=compose(x,b);",
    ],
)
def test_missing_evidence(body):
    kind, evidence = _classify(body)
    assert kind == "unknown"
    assert evidence.get("writes_at_use") or any(
        x["kind"] == "unresolved" and x["reason"] for x in evidence["low"] + evidence["high"]
    )


@pytest.mark.parametrize(
    "extra",
    [
        "pair(i,b);",
        "touch(&pair);",
        "pair(a);",
    ],
)
def test_call_boundary(extra):
    kind, evidence = _classify(
        "pair(a,b);" + extra, "static void pair(uint8_t x,uint8_t y){ compose(x,y); }"
    )
    assert kind == "unknown"
    assert any(x["kind"] == "unresolved" for x in evidence["low"] + evidence["high"])


def test_recovery_preserves_byte_operands_and_storage_pairs():
    fn = CParser().parse(HEADER + """
        uint16_t play(uint8_t i) {
            uint8_t l = L[i], h = H[i];
            uint16_t first = ((uint16_t)h << 8) | l;
            return first + (((uint16_t)b << 8) | a);
        }""").ext[-1]
    for node in cn.walk(fn):
        if wordviews.join(node):
            cn.prov(node).word_kind = "computed"
    (out,), rows = wordviews.recover([fn], byte_sources=STATE)
    by_kind = {row["composition"]: row for row in rows}
    assert "producers" not in by_kind["paired"]
    assert by_kind["state_bytes"]["producers"]["high"][0]["address"] == 9
    assert [query.callee(call) for call in query.calls(out)] == ["word_join", "word_join"]


@pytest.mark.parametrize(
    "pc,write,known", [(12, False, True), (None, False, False), (12, True, False)]
)
def test_companion_evidence(pc, write, known):
    fn = CParser().parse(HEADER + """
        void play(uint8_t i) {
            compose(data_at(bytes,i), row(i)->field);
        }""").ext[-1]
    access = cn.Origin((20,), False, (0, 255), frozenset(), "", "data")
    for call in query.calls(fn):
        if query.callee(call) == "data_at":
            marker = cn.prov(query.arguments(call)[0])
            marker.origin = access
            marker.companions = (cn.Origin((pc,), write, (0, 255), frozenset(), "", "data"),)
        if query.callee(call) == "row":
            obj = cn.ident("fields")
            cn.prov(obj).origin = access
            cn.prov(call).halves = (obj,)
    analyse = cache(wordviews._analyse)
    (site,) = analyse(fn)[3]["compose"]
    kind, evidence = wordorigins.Origins([fn], ("play",), analyse).classify(fn, site[0], *site[1])
    if known:
        assert kind == "indexed_bytes"
        assert evidence["low"][0]["pcs"] == [12, 20]
        assert evidence["high"][0]["object"] == "fields"
    else:
        assert kind == "unknown"
        assert evidence["low"][0]["kind"] == "unresolved"
        assert evidence["high"][0]["object"] == "fields"


def test_constant_mapping():
    kind, evidence = _classify("compose(zero, 42);")
    assert kind == "constant_bytes"
    assert [evidence[k][0]["value"] for k in ("low", "high")] == [0, 42]


def test_projected_state():
    kind, evidence = _classify(
        "struct result v = step(i); uint8_t lo = v.first; uint8_t hi = v.second; compose(lo,hi);",
        """static struct result step(uint8_t x){
            if(x) return (struct result){a,b};
            return (struct result){b,a};
        }""",
        result_types={(("first", "uint8_t"), ("second", "uint8_t")): "struct result"},
    )
    assert kind == "state_bytes"
    assert {x["address"] for x in evidence["low"]} == {4, 9}
    assert {x["function"] for x in evidence["high"]} == {"step"}


@pytest.mark.parametrize(
    "body, kind",
    [
        ("compose(2,H[i]);", "fixed_low"),
        ("compose(L[i],zero);", "fixed_high"),
        ("compose(i ? 1 : 2,H[i]);", "selected_low"),
        ("compose(a,H[i]);", "state_low"),
        ("compose(i&15,b);", "state_high"),
        ("compose(L[i],i>>2);", "shifted_high"),
        ("compose(L[i],H[i]^255);", "packed_bits"),
        ("uint8_t x = i ? i+1 : L[i]; compose(x,H[i]);", "loaded_or_updated"),
        ("uint8_t x; if (i) trap(0); else x = a; compose(x,b);", "state_bytes"),
    ],
)
def test_mixed(body, kind):
    assert _classify(body)[0] == kind


def test_static_helper_returns():
    helper = """static uint8_t get(uint8_t n) {
        if (n) return H[n];
        return 0;
    }"""
    kind, proof = _classify("compose(L[i],get(i));", helper)
    assert kind == "selected_high"
    assert {x["function"] for x in proof["high"]} == {"get"}
    assert {x["expression"] for x in proof["high"]} == {"H[n]", "0"}


def test_registered_objects():
    sources = {"obj": {"object": "obj", "region": "R2", "address": 14}}
    kind, proof = _classify("compose(data_at(obj,i), H[i]);", globals_=sources)
    assert kind == "indexed_bytes"
    assert proof["low"][0]["region"] == "R2"
    assert _classify("uint8_t obj[3]; compose(obj[i],H[i]);", globals_=sources)[0] == "unknown"


def test_rhs_before_store():
    fn = CParser().parse(HEADER + """
        void play(void) { b = (((uint16_t)b << 8) | a) >> 1; }
    """).ext[-1]
    for node in query.walk(fn):
        if wordviews.join(node):
            cn.prov(node).word_kind = "computed"
    _, (row,) = wordviews.recover([fn], byte_sources=STATE)
    assert row["composition"] == "state_bytes"
    assert row["producers"]["high"][0]["address"] == 9


def test_self_assignment_call_arguments():
    kind, proof = _classify(
        "uint8_t x = L[i]; x = keep(x); compose(x,H[i]);",
        "static uint8_t keep(uint8_t n) { return n; }",
    )
    assert kind == "indexed_bytes"
    assert proof["low"][0]["expression"] == "L[i]"


@pytest.mark.parametrize(
    "body",
    [
        "uint8_t x = a; compose(x, opaque());",
        "uint8_t x = i; compose(x, b);",
        "uint8_t x = i; if (i) x = a; compose(x, b);",
    ],
)
def test_diagnostic_expression(body):
    kind, evidence = _classify(body)
    assert kind == "unknown"
    assert all(entry["expression"] for entry in evidence["low"] + evidence["high"])


@pytest.mark.parametrize("other,kind", [("i + 2", "added_high"), ("i >> 1", "unknown")])
def test_added_high_requires_addition_on_every_path(other, kind):
    got, evidence = _classify(f"""
        uint8_t value = L[i];
        uint8_t adjusted = value + H[i];
        if (a) adjusted = {other};
        compose(value,adjusted);
    """)
    assert got == kind
    assert evidence["low"][0]["pcs"] == [100]
    assert {x["expression"] for x in evidence["high"]} == {
        "value + H[i]",
        other,
    }

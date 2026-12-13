"""Declared tables (``docs/extents.md``, *Declared tables*): a layout given from outside in
place of the detected one, its sites placed and its overruns computed from the run facts, and
the lift with no table detection at all."""

import json
import re

import pytest

import test_cgen as T
import test_extents as TE
from test_certified import proof, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen, extents

pytestmark = T.pytestmark


def table(start, end, **kw):
    """A declared table's JSON."""
    return {"start": start, "end": end, **kw}


def declared_of(src, tables):
    """``(Declared, labels)`` of ``src``'s certified play runs over ``tables(labels)``."""
    img, labels, _ = T.assemble(src)
    facts, _ = proof(img, labels, ("play",), accs=[0])
    code = TE.code_ranges(src)
    lay = extents.declared(
        facts, [bytes(img)], [labels["play"]], [T.W.IO], TE.names, code, tables(labels)
    )
    return lay, labels


def translations(prefix, src, *tables):
    """``(labels, img, [(c, h, info)])``: ``src`` translated with its run facts from both start
    states, once per ``tables`` (a function of the labels)."""
    variants = [(lambda lb, t=t: {"tables": t(lb) if callable(t) else t}) for t in tables]
    labels, img, *out = translated(prefix, src, *variants)
    return labels, img, out


def stores_tables(lb):
    """STORES' two arrays as detection finds them, with their overrunning sites."""
    return {
        "tables": [table(lb["src"], lb["dst"]), table(lb["dst"], lb["after"])],
        "overruns": [
            {"pc": lb["rd"], "store": False, "table": lb["src"]},
            {"pc": lb["wr"], "store": True, "table": lb["dst"]},
        ],
    }


def parallel_tables(lb):
    """PARALLEL's two arrays as detection finds them."""
    return {"tables": [table(lb["alo"], lb["ahi"]), table(lb["ahi"], lb["ahi"] + 3)]}


@pytest.mark.parametrize(
    "src,tables",
    [(TE.STORES, stores_tables), (TE.PARALLEL, parallel_tables)],
)
def test_declaring_the_detected_tables_lifts_the_same_c(prefix, src, tables):
    """Tables declared as detection finds them give the detected lift's ``.c`` and headers,
    their objects ``declared`` and their overruns the detected ones."""
    _, _, [(c0, h0, i0), (c1, h1, i1)] = translations(prefix, src, None, tables)
    assert c1 == c0 and h1 == h0 and i1["headers"] == i0["headers"]
    assert i1["overruns"] == i0["overruns"]
    got, want = i1["extents"], i0["extents"]
    assert {o["proof"]["kind"] for o in got["objects"]} == {"declared"}
    assert [(o["start"], o["end"]) for o in got["objects"]] == [
        (o["start"], o["end"]) for o in want["objects"]
    ]
    assert [o["overruns"] for o in got["objects"]] == [o["overruns"] for o in want["objects"]]
    assert not got["diagnostics"] and got["counts"]["declared"] == len(want["objects"])


def test_a_detected_layout_declares_itself():
    """A detected layout's declaration (its objects, overruns and blocks) round-trips through
    its JSON form and places every site as detection does."""
    lay, lb = TE.layout_of(TE.SWEEP)
    decl = extents.declaration(lay)
    assert extents.Declaration.from_json(json.loads(json.dumps(decl.json()))) == decl
    assert decl.blocks == [(lb["buf"], lb["buf"] + 6)]
    again, _ = declared_of(TE.SWEEP, lambda _: decl)
    assert again.block == lay.block and again.of_site.keys() == lay.of_site.keys()
    assert not again.overruns() and not again.diagnostics


def test_a_shorter_declared_table_overruns_into_its_last_entry(prefix, tmp_path):
    """A first array declared one entry short has its read past it take its new last entry,
    and a second declared one entry long none: the lift reads so, and replays against the
    original applying the declared sites' rules."""

    def short(lb):
        return {"tables": [table(lb["alo"], lb["alo"] + 2), table(lb["ahi"], lb["ahi"] + 4)]}

    labels, img, [(c, _, info)] = translations(prefix, TE.PARALLEL, short)
    lo, ahi = labels["alo"], labels["ahi"]
    over = {o["pc"]: o for o in info["overruns"]}
    assert set(over) == {labels["lo"]}
    assert over[labels["lo"]]["ok"] == [[lo, lo + 1]] and over[labels["lo"]]["last"] == [
        [lo + 1, 1]
    ]
    assert TE.bounded(T.body_of(c, "play"), info, TE.LAST, 1)
    assert [(o["start"], o["end"]) for o in info["extents"]["objects"]] == [
        (lo, lo + 2),
        (ahi, ahi + 4),
    ]
    for got in TE.attributed(tmp_path, img, labels, c, info):
        assert set(got.hits) == {labels["lo"]} and TE.explained(got)


def test_a_record_table_takes_the_same_field_of_its_last_record():
    """A table of two-byte records read past its end takes the read's field of the last
    record."""
    lay, lb = declared_of(TE.TYPED, lambda lb: {"tables": [table(lb["cnt"], lb["hi"], stride=2)]})
    [r] = lay.overruns()
    assert (r.pc, r.past, r.start, r.end) == (lb["rd"], [lb["hi"]], lb["cnt"], lb["hi"])
    assert r.last == lb["cnt"] + 3 and lay.extent(lb["rd"], False)[2] == 2


def test_a_site_takes_the_narrowest_view_holding_its_base():
    """A site based in a view of a table overruns the view, not the table; with the table
    alone nothing overruns."""
    lay, lb = declared_of(
        TE.TYPED,
        lambda lb: {
            "tables": [
                table(
                    lb["lo"],
                    lb["end"],
                    name="lohi",
                    views=[
                        table(lb["lo"], lb["hi"] + 1, name="wide"),
                        table(lb["lo"], lb["hi"], name="lo"),
                    ],
                )
            ]
        },
    )
    [r] = lay.overruns()
    assert (r.start, r.end, r.last) == (lb["lo"], lb["hi"], lb["lo"] + 2)
    assert lay.json()["objects"][0]["name"] == "lo"
    flat, _ = declared_of(TE.TYPED, lambda lb: {"tables": [table(lb["lo"], lb["end"])]})
    assert not flat.overruns() and flat.counts()["declared"] == 1


def test_contradicted_unplaced_and_undeclared_sites_are_diagnostics():
    """A declared overrun of a site that stays inside its table, of no site, or of another
    table than the one it overruns, an overrun not declared, and a site no declared table
    holds are each a diagnostic, not dropped."""
    lay, lb = declared_of(
        TE.STORES,
        lambda lb: {
            "tables": [table(lb["src"], lb["dst"])],
            "overruns": [
                {"pc": lb["play"], "store": False, "table": lb["src"]},
                {"pc": lb["rd"], "store": False, "table": lb["dst"]},
            ],
        },
    )
    got = {(d["kind"], d["site"]) for d in lay.diagnostics}
    assert got == {
        ("contradicted", extents.label(lb["play"], False)),
        ("contradicted", extents.label(lb["rd"], False)),
        ("unplaced", extents.label(lb["wr"], True)),
    }
    assert lay.counts()["diagnostics"] == 3 and lay.json()["diagnostics"] == lay.diagnostics
    assert lay.extent(lb["wr"], True) is None
    lay, lb = declared_of(
        TE.STORES,
        lambda lb: {
            "tables": [table(lb["src"], lb["after"] + 1)],
            "overruns": [{"pc": lb["rd"], "store": False, "table": lb["src"]}],
            "blocks": [],
        },
    )
    assert [(d["kind"], d["site"]) for d in lay.diagnostics] == [
        ("contradicted", extents.label(lb["rd"], False))
    ]
    lay, lb = declared_of(
        TE.STORES,
        lambda lb: {
            "tables": [table(lb["src"], lb["dst"]), table(lb["dst"], lb["after"])],
            "overruns": [
                {"pc": lb["rd"], "store": False, "table": 0x10},
                {"pc": lb["wr"], "store": True, "table": lb["src"]},
            ],
        },
    )
    kinds = sorted((d["kind"], d["site"], d["detail"]) for d in lay.diagnostics)
    assert kinds == [
        ("contradicted", extents.label(lb["rd"], False), "declared table $0010 is no table"),
        (
            "contradicted",
            extents.label(lb["wr"], True),
            f"overruns ${lb['dst']:04X}, not the declared ${lb['src']:04X}",
        ),
    ]
    lay, lb = declared_of(
        TE.STORES,
        lambda lb: {"tables": [table(lb["src"], lb["dst"]), table(lb["dst"], lb["after"])]},
    )
    assert not lay.diagnostics and len(lay.overruns()) == 2
    lay, lb = declared_of(
        TE.STORES,
        lambda lb: {
            "tables": [table(lb["src"], lb["dst"]), table(lb["dst"], lb["after"])],
            "overruns": [{"pc": lb["wr"], "store": True, "table": lb["dst"]}],
        },
    )
    assert [(d["kind"], d["site"], d["detail"]) for d in lay.diagnostics] == [
        (
            "undeclared",
            extents.label(lb["rd"], False),
            f"accesses past ${lb['src']:04X}..${lb['dst'] - 1:04X}",
        )
    ]


def test_a_declared_block_is_no_table_access():
    """A site sweeping a declared block across a table's end is a block operation: no
    table's, no overrun; a declared overrun of it is a diagnostic."""
    clr = TE.layout_of(TE.SWEEP)[0].block
    lay, lb = declared_of(
        TE.SWEEP,
        lambda lb: {
            "tables": [table(lb["buf"], lb["tab"]), table(lb["tab"], lb["end"])],
            "blocks": [{"start": lb["buf"], "end": lb["end"]}],
            "overruns": [{"pc": k[0], "store": k[1], "table": lb["buf"]} for k in clr],
        },
    )
    assert lay.block == set(clr) and not lay.overruns() and lay.counts()["blocks"] == 1
    assert [o["start"] for o in lay.objects] == [lb["tab"]]
    assert [d["detail"] for d in lay.diagnostics] == ["a block operation"]


@pytest.mark.parametrize(
    "bad",
    [
        {"tables": [{"start": 5, "end": 5}]},
        {"tables": [{"start": 0, "end": 4, "stride": 0}]},
        {"tables": [{"start": 0, "end": 4, "views": [{"start": 2, "end": 6}]}]},
    ],
)
def test_a_malformed_declaration_is_refused(bad):
    """An empty or reversed range, a stride below one or a view outside its table."""
    with pytest.raises(ValueError):
        extents.Declaration.from_json(bad)


def test_the_json_form_round_trips_names_fields_and_views():
    """A declaration's JSON form keeps its names, fields, views (their stride their table's
    unless given) and overruns."""
    d = {
        "tables": [
            {
                "start": 16,
                "end": 28,
                "stride": 3,
                "name": "voice",
                "fields": [{"offset": 0, "name": "lo"}, {"offset": 2, "name": "ctl"}],
                "views": [{"start": 19, "end": 28, "stride": 3, "name": "rest"}],
            }
        ],
        "blocks": [{"start": 16, "end": 40}],
        "overruns": [{"pc": 4096, "store": True, "table": 16}],
    }
    decl = extents.Declaration.from_json(d)
    assert decl.json() == d and decl.tables[0].views[0].stride == 3
    assert decl.overruns == {(4096, True): 16}
    assert extents.Declaration.from_json({}).json() == {"tables": [], "blocks": []}


def test_no_detection_lifts_with_no_extent_objects(prefix):
    """With no table detection the lift with run facts makes no extent object: the ``.c`` of
    no declared tables, none of detection's last-entry reads or guarded stores, no
    ``info["extents"]``."""
    _, _, [(c0, _, i0), (c1, h1, i1), (c2, h2, _)] = translations(
        prefix, TE.STORES, None, extents.NONE, {"tables": []}
    )
    assert c1 == c2 and h1 == h2 and c1 != c0
    assert "upto(" in c0 and "upto(" not in c1 and "extents" not in i1 and "extents" in i0
    assert not any(o.get("extent") for o in i1["overruns"])


def test_declared_tables_need_run_facts():
    """Declared tables are placed by run facts: without them they are refused; no detection
    without them is the plain lift."""
    img, labels, _ = T.assemble(TE.STORES)
    ents = [(labels["init"], "init"), (labels["play"], "play")]
    with pytest.raises(ValueError):
        cgen.lift(img, ents, [T.W.IO], tables={"tables": []})
    p, _ = cgen.lift(img, ents, [T.W.IO], tables=extents.NONE)
    assert p.extents is None


#: Three-byte records, two whole and a third of two bytes: play sends each record's three
#: fields, the second inside the partial record and the third past its end, the next record's
#: second field, and a record of the table after them.
PARTIAL = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
        LDA voice,X
        STA $C000
in:     LDA voice+1,X
        STA $C001
past:   LDA voice+2,X
        STA $C010
nxt:    LDA voice+4,X
        STA $C011
        LDA after,X
        STA $C012
        INX
        INX
        INX
        CPX #9
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
voice:  .byte 1,2,3,4,5,6,7,8
after:  .byte 9,10,11,12,13,14,15
end:
"""


def partial_tables(lb):
    """PARTIAL's records declared up to the end of the partial third one, and the table after
    them."""
    return {
        "tables": [
            table(lb["voice"], lb["after"], stride=3, name="voice"),
            table(lb["after"], lb["end"], stride=3),
        ]
    }


def test_a_field_of_a_partial_last_record_bounds_at_that_record():
    """A field the partial last record holds takes that record's entry as its last valid one,
    also read past the table from the next record's base; a field past the partial record's
    end takes the record before it."""
    lay, lb = declared_of(PARTIAL, partial_tables)
    v = lb["voice"]
    assert lay.extent(lb["in"], False)[3] == v + 7
    assert lay.extent(lb["past"], False)[3] == v + 5
    assert [(r.pc, r.past, r.last) for r in lay.overruns()] == [
        (lb["past"], [v + 8], v + 5),
        (lb["nxt"], [v + 10], v + 7),
    ]


def test_a_partial_last_record_lifts_and_replays_as_the_original(prefix, tmp_path):
    """Lifted over the declared records, each read clamped, the read inside the partial last
    record reaches it, the next record's read past the table takes it, and the read past its
    end takes the record before: both states replay against the original, the differences
    the overrunning sites'."""
    labels, img, [(c, _, info)] = translations(prefix, PARTIAL, partial_tables)
    v, past, nxt = labels["voice"], labels["past"], labels["nxt"]
    over = {o["pc"]: o["last"] for o in info["overruns"]}
    assert over == {past: [[v + 5, 1]], nxt: [[v + 7, 1]]}
    bounds = re.findall(r"table\d+\[upto\(.+, (\w+_LAST\w*)\)\]", T.body_of(c, "play"))
    assert len(bounds) == 4
    for h in info["headers"].values():
        got = [int(re.search(rf"#define {b} 0x(\w+)", h)[1], 16) for b in bounds]
        assert got == [6, 6, 3, 3]
    for got in TE.attributed(tmp_path, img, labels, c, info):
        assert set(got.hits) == {past, nxt} and TE.explained(got)


def test_a_detected_partial_last_record_declares_itself():
    """Detection ends PARTIAL's records at the partial third one, each field's last valid
    entry in the last record holding it; its declaration keeps that end and the same entries."""
    lay, lb = TE.layout_of(PARTIAL)
    v = lb["voice"]
    decl = extents.declaration(lay)
    assert (decl.tables[0].start, decl.tables[0].end, decl.tables[0].stride) == (v, v + 8, 3)
    again, _ = declared_of(PARTIAL, lambda _: decl)
    for k in ("in", "past", "nxt"):
        assert again.extent(lb[k], False) == lay.extent(lb[k], False)
    assert [lay.extent(lb[k], False)[3] for k in ("in", "past", "nxt")] == [v + 7, v + 5, v + 7]

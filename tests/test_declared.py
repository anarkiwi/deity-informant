"""Lifts over declared tables (darc-cyty's ``docs/extents.md``, *Declared tables*): a layout
given from outside in place of the detected one lifting as detection's does, and the lift with no
table detection at all."""

import re

import pytest

import test_cgen as T
import test_extents as TE
from test_certified import translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from darc_cyty import extents
from deity_informant import cgen

pytestmark = T.pytestmark


def table(start, end, **kw):
    """A declared table's JSON."""
    return {"start": start, "end": end, **kw}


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


def test_a_shorter_declared_table_reads_on_into_its_overrun_entries(prefix, tmp_path):
    """A first array declared one entry short has its read past it read on plainly into its
    overrun entries, the song data the original reads, and a second declared one entry long
    none: no site is a rule, and both states replay exactly as the original."""

    def short(lb):
        return {"tables": [table(lb["alo"], lb["alo"] + 2), table(lb["ahi"], lb["ahi"] + 4)]}

    labels, img, [(c, _, info)] = translations(prefix, TE.PARALLEL, short)
    lo, ahi = labels["alo"], labels["ahi"]
    assert not info["overruns"]
    assert TE.bounded(T.body_of(c, "play"), info, TE.OVER, 2, "_OVERRUN")
    objs = info["extents"]["objects"]
    assert [(o["start"], o["end"]) for o in objs] == [(lo, lo + 2), (ahi, ahi + 4)]
    assert objs[0]["entries"] == [[lo + 2, ahi, "data"]]
    assert TE.replays(tmp_path, img, labels, c, info)


def test_no_detection_lifts_with_no_extent_objects(prefix):
    """With no table detection the lift with run facts makes no extent object: the ``.c`` of
    no declared tables, none of detection's guarded stores, no ``info["extents"]``."""
    _, _, [(c0, _, i0), (c1, h1, i1), (c2, h2, _)] = translations(
        prefix, TE.STORES, None, extents.NONE, {"tables": []}
    )
    assert c1 == c2 and h1 == h2 and c1 != c0
    assert "_END" in c0 and "_END" not in c1 and "extents" not in i1 and "extents" in i0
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


def test_a_partial_last_record_lifts_and_replays_as_the_original(prefix, tmp_path):
    """Lifted over the declared records, every read is plain, the records' view holding its
    overrun entries up to the furthest the reads reach: both states replay exactly as the
    original."""
    labels, img, [(c, _, info)] = translations(prefix, PARTIAL, partial_tables)
    assert not info["overruns"] and "upto" not in c
    names = set(re.findall(r"\b(table\d+)\[", T.body_of(c, "play")))
    for h in info["headers"].values():
        over = {
            n: int(m[1], 16) for n in names if (m := re.search(rf"#define {n}_OVERRUN 0x(\w+)", h))
        }
        lens = {n: int(re.search(rf"#define {n}_LEN (\d+)", h)[1]) for n in over}
        assert over and all(lens[n] > over[n] for n in over)
    assert TE.replays(tmp_path, img, labels, c, info)


def test_store_extent_below_view(prefix, tmp_path):
    """Every indexed store lands beyond the declared array, in a separate memory span."""
    src = """
init:   LDA #10
        STA cnt
        RTS
play:   LDX cnt
        LDA #1
wr:     STA $3000,X
        LDA $300A
        STA $C000
        INX
        CPX #13
        BNE keep
        LDX #10
keep:   STX cnt
        RTS
cnt:    .byte 0
end:
"""

    def declared(lb):
        return {
            "tables": [table(0x3000, 0x3003)],
            "overruns": [{"pc": lb["wr"], "store": True, "table": 0x3000}],
        }

    lb, img, [(c, _, info)] = translations(prefix, src, declared)
    for got in TE.attributed(tmp_path, img, lb, c, info):
        assert got.hits == {lb["wr"]: 1}
        assert got.differ[0] == (1, [0xC000]) and TE.explained(got)

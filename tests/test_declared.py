"""Lifts over declared tables (deity-informant-memory's ``docs/extents.md``, *Declared tables*):
a layout
given from outside in place of the detected one lifting as detection's does, and the lift with no
table detection at all."""

import pytest

import test_cgen as T
import test_extents as TE
from test_certified import lifted, plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.memory_adapter import extents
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
        "tables": [table(lb["src"], lb["dst"]), table(lb["dst"], lb["after"] + 1)],
        "overruns": [{"pc": lb["rd"], "store": False, "table": lb["src"]}],
    }


def parallel_tables(lb):
    """PARALLEL's two arrays as detection finds them."""
    return {"tables": [table(lb["alo"], lb["ahi"]), table(lb["ahi"], lb["ahi"] + 3)]}


@pytest.mark.parametrize(
    "src,tables",
    [(TE.STORES, stores_tables), (TE.PARALLEL, parallel_tables)],
)
def test_declaring_the_detected_tables_lifts_the_same_c(prefix, src, tables):
    """An explicit layout with the same boundaries preserves code and initial storage."""
    p, labels = lifted(src)
    declared, _ = lifted(src, tables=tables(labels))
    assert [(o["start"], o["end"]) for o in p.extents.objects] == [
        (o["start"], o["end"]) for o in declared.extents.objects
    ]
    assert declared.extents.overruns() == p.extents.overruns()
    _, _, [(c0, h0, i0), (c1, h1, i1)] = translations(prefix, src, None, tables)
    assert c1 == c0 and h1 == h0 and i1["headers"] == i0["headers"]


def test_a_shorter_declared_table_reads_on_into_its_overrun_entries(prefix, tmp_path):
    def short(lb):
        return {"tables": [table(lb["alo"], lb["alo"] + 2), table(lb["ahi"], lb["ahi"] + 4)]}

    labels, img, [(c, _, info)] = translations(prefix, TE.PARALLEL, short)
    program, _ = lifted(TE.PARALLEL, tables=short(labels))
    lo = labels["alo"]
    assert [(r.pc, r.past) for r in program.extents.overruns()] == [
        (labels["lo"], [lo + 2, lo + 3])
    ]
    plays(tmp_path, img, labels, c, info, 9)


def test_no_detection_lifts_with_no_extent_objects(prefix):
    p, _ = lifted(TE.STORES, tables=extents.NONE)
    assert p.extents is None
    _, _, [(c1, h1, _), (c2, h2, _)] = translations(prefix, TE.STORES, extents.NONE, {"tables": []})
    assert c1 == c2 and h1 == h2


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
    """Read through the final partial record and into its neighbor."""
    labels, img, [(c, _, info)] = translations(prefix, PARTIAL, partial_tables)
    p, _ = lifted(PARTIAL, tables=partial_tables(labels))
    end = labels["after"]
    assert max(p.proof.accesses[labels["in"], False]) == end - 1
    assert max(p.proof.accesses[labels["past"], False]) == end
    assert max(p.proof.accesses[labels["nxt"], False]) == end + 2
    plays(tmp_path, img, labels, c, info, 9)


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
    p, _ = lifted(src, tables=declared(lb))
    assert p.proof.accesses[lb["wr"], True] == {0x300A, 0x300B, 0x300C}
    plays(tmp_path, img, lb, c, info, 9)

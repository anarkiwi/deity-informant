"""Table extents (``docs/extents.md``): each indexed table's start and end from the code's
dataflow over certified run facts (anchors, code index ranges, value flow, parallel arrays of an
index family, records), block sweeps, overrun entries by kind, and the lift reading a table on
past its end as the original does and making no store past it."""

import re
import subprocess
import sys

import pytest

import cgenplay
import test_cgen as T
from test_certified import both, lifted, proof
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import extents
from deity_informant.cgen import harness
from deity_informant.devices import Named

pytestmark = T.pytestmark

#: Two arrays one counter reads one past their three entries: into the second, past its end.
PARALLEL = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
lo:     LDA alo,X
        STA $C000
hi:     LDA ahi,X
        STA $C001
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
alo:    .byte 1,2,3
ahi:    .byte 4,5,6
pad:    .byte 9
end:
"""
#: One table two sites read from bases five apart over disjoint index values.
OFFSET = """
play:   LDX cnt
        CPX #2
        BCS far
near:   LDA tab,X
        JMP out
far:    LDA tab+5,X
out:    STA $C010
        INX
        CPX #8
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
tab:    .byte 0,1,2,3,4,5,6,7,8,9,10,11,12
end:
"""
#: A table of low bytes a counter reads, then a byte play names only by an absolute operand.
TYPED = """
play:   LDX cnt
rd:     LDA lo,X
        STA $C000
        LDA hi
        STA $C001
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
lo:     .byte 1,2,3
hi:     .byte 4
end:
"""
#: A loop clears a buffer and the table after it; play then reads the table.
SWEEP = """
play:   LDX #0
        LDA #0
clr:    STA buf,X
        INX
        CPX #6
        BNE clr
        LDY cnt
rd:     LDA tab,Y
        STA $C010
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
cnt:    .byte 0
buf:    .byte 7,7,7
tab:    .byte 1,2,3
end:
"""
#: Play bumps a second array from a first by a counter one past their entries; it sends `after`.
STORES = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
rd:     LDA src,X
        CLC
        ADC #1
wr:     STA dst,X
        STA $C000
        LDA after
        STA $C001
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
src:    .byte 1,2,3
dst:    .byte 0,0,0
after:  .byte $55
end:
"""


def bounded(body, info, pattern, n, suffix=""):
    """Whether ``pattern`` (a regex with a group naming a ``.h`` bound, less ``suffix``)
    matches ``body`` and every header of ``info`` defines that bound as ``n``: the bounds are
    song data, named."""
    m = re.search(pattern, body)
    return bool(m) and all(
        re.search(rf"#define {m[1]}{suffix} 0x{n:02X}\b", h) for h in info["headers"].values()
    )


#: A table whose index's value flow runs over two parallel arrays into a table past them.
ACROSS = """
init:   LDA #0
        STA cnt
        STA idx
        RTS
play:   LDX cnt
        LDA alo,X
        STA $C000
        LDA ahi,X
        STA $C001
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX cnt
        INC idx
        LDA idx
        AND #$0F
        TAY
        LDA t,Y
        STA $C003
        LDA idx
        LSR
        AND #1
        TAX
        LDA u,X
        STA $C002
        RTS
cnt:    .byte 0
idx:    .byte 0
t:      .byte 7,8
alo:    .byte 1,2,3
ahi:    .byte 4,5,6
u:      .byte 9,9,9
pad:    .byte 0,0,0,0,0,0,0,0
end:
"""

#: A plain read of a table, the view's name its group: with ``bounded``'s suffix
#: ``_OVERRUN``, the first of its overrun entries.
OVER = r"\b(table\d+)\[R\d+\[0\]\]"


def names(a):
    """The device register at ``a``: a word's halves at $C000 and $C001."""
    return {0xC000: Named("V_LO", None, 0xC000), 0xC001: Named("V_HI", None, 0xC001)}.get(a)


def code_ranges(src):
    """The index ranges of ``src``'s lift (:func:`deity_informant.ranges.index_ranges`)."""
    labels = T.assemble(src)[1]
    return lifted(src, tuple(e for e in ("init", "play") if e in labels))[0].ranges


def layout_of(src, entries=("play",)):
    """``(Layout, labels)`` of ``src``'s certified runs, its code ranges its lift's."""
    img, labels, _ = T.assemble(src)
    facts, _ = proof(img, labels, entries, accs=[0])
    code = code_ranges(src)
    return extents.layout(facts, [bytes(img)], [labels["play"]], [T.W.IO], names, code), labels


def object_at(lay, addr):
    """The object of ``lay`` starting at ``addr``."""
    [o] = [o for o in lay.objects if o["start"] == addr]
    return o


def attributed(tmp_path, img, labels, c, info):
    """Per start state, the :class:`harness.Attributed` of ``c``'s replay of init and nine
    play calls against the original, its differences traced to the accepted extent sites."""
    out = []
    calls = [("play", 0)] * 9
    for a in (0, 1):
        d = tmp_path / str(a)
        d.mkdir(parents=True, exist_ok=True)
        lib = T.compiled(d, c, info["headers"][a])
        out.append(
            harness.attribute(
                lib,
                img,
                {n: labels[n] for n in ("init", "play")},
                [("init", a), *calls],
                [T.W.IO],
                harness.accepted(info),
                noarg=set(T.NOARG.findall(c)),
                status=set(T.STATUS.findall(c)),
            )
        )
    return out


def explained(got):
    """Whether each difference of :class:`harness.Attributed` ``got`` has its sites."""
    every = {(n, a) for n, addrs in got.differ for a in addrs}
    return (
        every == set(got.by_site) | set(got.joint)
        and all(got.by_site.values())
        and all(got.joint.values())
    )


def test_parallel_arrays_end_at_the_next_and_share_its_domain():
    """Two arrays one counter indexes are parallel: the first ends at the second's start, its
    anchor, the second after as many entries; a read past either reaches as far as the
    counter's code range, its overrun entries song data."""
    lay, lb = layout_of(PARALLEL, ("init", "play"))
    lo, hi = object_at(lay, lb["alo"]), object_at(lay, lb["ahi"])
    assert (lo["end"], hi["end"]) == (lb["ahi"], lb["ahi"] + 3)
    assert (lo["proof"]["kind"], hi["proof"]["kind"]) == ("anchor", "parallel")
    over = {(r.pc, r.store): (r.past, r.reach) for r in lay.overruns()}
    assert over == {
        (lb["lo"], False): ([lb["ahi"]], lb["ahi"] + 1),
        (lb["hi"], False): ([lb["pad"]], lb["pad"] + 1),
    }
    assert lay.extent(lb["lo"], False) == (lb["alo"], lb["ahi"], 1, lb["ahi"] + 1, lb["alo"])
    assert (lo["entries"], hi["entries"]) == (
        [[lb["ahi"]] * 2 + ["data"]],
        [[lb["pad"]] * 2 + ["data"]],
    )
    assert lay.counts()["parallel"] == lay.counts()["anchor"] == 1
    assert lay.counts()["overruns"] == 2 and lay.counts()["entries_data"] == 2
    [(_, rng, _)] = lay.families()
    assert rng == {lb["alo"]: (0, 3), lb["ahi"]: (0, 3)}


def test_bases_over_disjoint_index_values_are_offset_views_of_one_array():
    """Sites a family applies to bases further apart than a stride over disjoint index values
    view one array: neither bounds the other and nothing overruns."""
    lay, lb = layout_of(OFFSET)
    [(_, rng, ks)] = lay.families()
    assert rng == {lb["tab"]: (0, 1), lb["tab"] + 5: (2, 7)}
    [arr] = lay.arrays(rng, ks)
    assert arr[1] == [lb["tab"], lb["tab"] + 5]
    assert not lay.overruns() and lay.counts()["parallel"] == 0


def test_a_byte_named_only_by_an_absolute_operand_is_no_anchor():
    """A byte the code names only as an absolute operand starts no table: the counter's
    table runs on to where the value flow of its index ends, and nothing overruns."""
    lay, lb = layout_of(TYPED)
    o = object_at(lay, lb["lo"])
    assert o["end"] == lb["lo"] + 4 and o["proof"]["kind"] == "flow"
    assert not lay.overruns() and len(lay.objects) == 1


def test_a_loop_sweeping_across_a_table_is_a_block_operation():
    """A loop clearing a buffer through the next table's bytes is a block operation over
    both, not an overrun of the buffer, and the table keeps its extent."""
    lay, lb = layout_of(SWEEP)
    clr = next(pc for pc in lay.P.insn if lay.P.insn[pc][0]["mn"] == "STA" and pc < lb["rd"])
    assert lay.block == {(clr, True)} and lay.counts()["blocks"] == 1
    assert not lay.overruns()
    assert object_at(lay, lb["tab"])["end"] == lb["tab"] + 3
    assert lay.json()["blocks"] == [
        {"pc": clr, "store": True, "first": lb["buf"], "last": lb["buf"] + 5}
    ]


def test_kinds_name_a_word_half_or_a_role():
    """A device register's kind is its word half by name, else a control value; address,
    index and code tags are their own."""
    got = [extents.kind(t) for t in ("SID_V_FREQ_LO", "SID_V_FREQ_HI", "SID_V_CTRL")]
    assert got == ["lo", "hi", "ctl"]
    got = [extents.kind(t) for t in ("alo", "ahi", "index", "opcode")]
    assert got == ["lo", "hi", "index", "opcode"]
    assert extents.gcd_stride([4, 10, 22]) == 6 and extents.gcd_stride([3]) == 1


def test_an_overrun_read_reads_on_and_no_store_is_made_past_an_array(prefix, tmp_path):
    """With the facts, each array is an object of its proven length: a read past the first
    reads its overrun entry, the second's first byte, plainly as the original does, and a
    store past the second is none, the one site ``info["overruns"]`` names; both states
    replay against the original, every difference the store's from its first overrun."""
    labels, img, _, (c, _, info) = both(prefix, STORES)
    body = T.body_of(c, "play")
    assert bounded(body, info, OVER, 3, "_OVERRUN") and "upto" not in c
    assert bounded(body, info, r"if \(.+? < (\w+_END\w*)\) \{\s*array\d+\[", 3)
    sites = {o["pc"]: o for o in info["overruns"]}
    dst = labels["dst"]
    assert set(sites) == {labels["wr"]} and sites[labels["wr"]]["ok"] == [[dst, dst + 2]]
    ext = info["extents"]
    assert ext["counts"]["enforced"] == 2 and not ext["unenforced"]
    assert ext["counts"]["entries_variable"] == 1
    for h in info["headers"].values():
        assert re.search(r"#define array\d+_LEN 3\b", h)
        assert re.search(r"#define table\d+_LEN 4\b", h)
    for got in attributed(tmp_path, img, labels, c, info):
        assert got.hits == {labels["wr"]: 4} and explained(got)
        assert got.differ and all(n >= 4 for n, _ in got.differ)


def test_an_overrun_read_of_a_constant_table_reads_its_neighbour(prefix, tmp_path):
    """A read-only table read past its parallel neighbour's start, a base the code names, is
    ``table<n>`` read plainly into its overrun entry, the neighbour's first byte; the
    neighbour read past its end, where the code names no base, reads on too. No site is a
    rule: both states replay exactly as the original."""
    labels, img, _, (c, _, info) = both(prefix, PARALLEL)
    assert bounded(T.body_of(c, "play"), info, OVER, 3, "_OVERRUN") and "upto" not in c
    assert not [o for o in info["overruns"] if o.get("extent")]
    assert info["extents"]["counts"]["parallel"] == info["extents"]["counts"]["anchor"] == 1
    assert replays(tmp_path, img, labels, c, info)


@pytest.mark.parametrize("src", [OFFSET, SWEEP])
def test_tables_no_access_overruns_have_no_overrun_sites(src):
    """Where nothing overruns, the layout reports no overrun and no unenforced site."""
    lay, _ = layout_of(src)
    assert lay.json()["counts"]["overruns"] == 0


def test_the_reference_is_the_original_under_the_trap_rule():
    """Under the trap rule the reference applies no site, the extent sites the accepted ones;
    under another rule it applies every site."""
    info = {"overruns": [{"pc": 1, "extent": True}, {"pc": 2}]}
    assert harness.rules(info, "trap") is None
    assert harness.accepted(info) == [{"pc": 1, "extent": True}]
    assert harness.rules(info, "zero") == info["overruns"]


def test_differing_addresses_compare_each_ones_accesses_in_order():
    """Two logs of one call differ at the addresses whose writes (or reads) differ in value,
    order or number, whatever the other addresses' interleaving."""
    got = [(1, 5, 1), (2, 6, 1), (3, 7, 1), (4, 1, 0)]
    want = [(2, 6, 1), (1, 5, 1), (3, 8, 1), (3, 8, 1), (4, 2, 0)]
    assert harness.differing(got, want) == [3, 4]
    assert not harness.differing(got, got)


#: Play stores its counter into an array one past its entries, then reloads it from there.
RELOAD = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
rd:     LDA src,X
        STA $C002
        TXA
wr:     STA dst,X
re:     LDA dst,X
        STA $C000
        LDA after
        STA $C001
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
src:    .byte 1,2,3
dst:    .byte 7,7,7
after:  .byte $55
end:
"""


def test_a_store_made_only_inside_its_array_forwards_nothing_to_a_reload(prefix, tmp_path):
    """A store past its array is none, so a reload of its address reads memory, not the
    value stored: the reload is made, past the array the byte the original holds there,
    and the translation makes what the original does with the store's rule, each difference
    from the original the store's from the call the original first overruns: the byte past
    the array the original overwrote differs from then on."""
    labels, img, _, (c, _, info) = both(prefix, RELOAD)
    body = T.body_of(c, "play")
    assert bounded(body, info, r"if \(.+? < (\w+_END\w*)\) \{\s*array\d+\[", 3)
    assert "upto" not in c
    assert {o["pc"] for o in harness.accepted(info)} == {labels["wr"]}
    for got in attributed(tmp_path, img, labels, c, info):
        assert got.hits == {labels["wr"]: 4}
        assert got.differ[0] == (4, [0xC000, 0xC001]) and explained(got)
        assert all(d == [0xC001] for n, d in got.differ[1:] if n % 4 != 0)
        assert got.by_site[(4, 0xC000)] == got.by_site[(4, 0xC001)] == [labels["wr"]]
        assert not got.joint
        assert got.report()["hits"] == {str(pc): 4 for pc in sorted(got.hits)}


def test_parallel_arrays_are_fields_of_one_record_type_with_its_words():
    """An index family's adjacent arrays are the fields of one record type over its index
    domain; a low and a high byte field of the same values are one word."""
    lay, lb = layout_of(PARALLEL, ("init", "play"))
    [t] = lay.types
    assert [(f["start"], f["end"]) for f in t["fields"]] == [
        (lb["alo"], lb["ahi"]),
        (lb["ahi"], lb["ahi"] + 3),
    ]
    assert t["records"] == 3 and t["words"] == [[lb["alo"], lb["ahi"]]]
    assert lay.json()["types"][0]["fields"][0] == [lb["alo"], lb["ahi"] - 1, ["V_LO"]]
    assert not layout_of(OFFSET)[0].types and not layout_of(TYPED)[0].types


def test_a_word_pairs_a_low_field_with_a_high_field_of_its_values():
    """A field taken only as low halves pairs with a field taken as their high halves, one
    never taken as low halves first, each field in one pair; address halves pair only at one
    sink; fields of other values or of no halves pair with none."""
    fields = [
        {"start": 1, "tags": ["X_LO"]},
        {"start": 2, "tags": ["Y_HI"]},
        {"start": 3, "tags": ["X_HI", "X_LO"]},
        {"start": 4, "tags": ["alo"]},
        {"start": 5, "tags": ["ahi", "index"]},
        {"start": 6, "tags": ["X_HI"]},
    ]
    assert extents.words(fields) == [[1, 6], [4, 5]]
    ptrs = [
        {"start": 1, "tags": ["alo"], "sinks": {"alo": {0x10}}},
        {"start": 2, "tags": ["ahi"], "sinks": {"ahi": {0x20}}},
        {"start": 3, "tags": ["ahi"], "sinks": {"ahi": {0x10}}},
    ]
    assert extents.words(ptrs) == [[1, 3]]
    assert extents.stem("SID_V_FREQ_HI") == ("SID_V_FREQ", 1) and extents.stem("index") is None


#: A counter play compares before an indexed read, and a masked one it reads a second table by.
GUARDED = """
play:   LDX cnt
        CPX #3
        BCS skip
gd:     LDA tab,X
        STA $C010
skip:   INX
        CPX #5
        BNE keep
        LDX #0
keep:   STX cnt
        LDA cnt
        AND #1
        TAY
mk:     LDA two,Y
        STA $C011
        RTS
cnt:    .byte 0
tab:    .byte 1,2,3
two:    .byte 4,5
end:
"""


def test_a_compare_or_mask_limiting_the_index_bounds_a_table():
    """An index the code compares with an immediate before the access, or masks, bounds the
    table it reads: its code index range ends it where no anchor comes first."""
    lay, lb = layout_of(GUARDED)
    gd, mk = lay.code[lb["gd"]], lay.code[lb["mk"]]
    assert gd.values[-1] + 1 == 3 and mk.values[-1] + 1 == 2
    assert any("compares X with #$03" in w for w in gd.why)
    assert object_at(lay, lb["tab"])["proof"]["kind"] == "anchor"
    two = object_at(lay, lb["two"])
    assert two["end"] == lb["two"] + 2 and two["proof"]["kind"] == "range"
    assert lay.counts()["range"] == 1 and lay.counts()["disagreements"] == 0


def test_a_code_range_past_where_the_value_flow_ends_a_table_is_a_disagreement():
    """A masked index the code lets past the end its value flow gives is reported, not
    chosen between."""
    src = TYPED.replace(
        "rd:     LDA lo,X", "        TXA\n        AND #7\n        TAX\nrd:     LDA lo,X"
    )
    lay, lb = layout_of(src)
    [d] = lay.json()["disagreements"]
    assert (d["proof"], d["end"], d["guard"]) == ("flow", lb["lo"] + 4, lb["lo"] + 8)
    assert lay.counts()["disagreements"] == 1


def test_the_command_line_reports_the_differences_and_their_sites(prefix, tmp_path, capsys):
    """``tools/cgenplay.py --proof`` replays a translation with extent sites against the
    original, naming each accepted site with the call it first overruns in."""
    img, labels, loaded = T.assemble(RELOAD)
    assert prefix is not None
    (tmp_path / "p.bin").write_bytes(bytes(img[loaded[0] : loaded[1]]))
    args = [str(tmp_path / "p.bin"), "--org", hex(loaded[0]), "--volatile", "0xC000-0xC100"]
    args += ["--entry", f"{labels['init']}:init", "--entry", f"{labels['play']}:play"]
    args += ["--init", "init", "--proof", "--calls", "init:0,play:0*9"]
    assert cgenplay.main([*args, "-o", str(tmp_path / "play")]) == 0
    out = capsys.readouterr().out
    assert f"${labels['wr']:04X} from call 4" in out
    assert "differ from the original" in out


#: A selector the song holds masks to two bits: the run reads one entry, the code four.
REACH = """
init:   RTS
play:   LDA sel
        AND #3
        TAX
rd:     LDA tab,X
        STA $C000
        RTS
sel:    .byte 3
tab:    .byte 1,2,3,4
pad:    .byte 9,9
end:
"""
#: A counter wrapping from one: the run never reads the table's first entry.
LATE = """
init:   LDA #1
        STA cnt
        RTS
play:   LDX cnt
rd:     LDA tab,X
        STA $C000
        INX
        CPX #4
        BNE keep
        LDX #1
keep:   STX cnt
        RTS
cnt:    .byte 1
tab:    .byte 1,2,3,4
pad:    .byte 9,9
end:
"""
#: A loop counting down to one reads a table one below its base; another table ends there.
EARLY = """
init:   RTS
play:   LDX #0
pr:     LDA prev,X
        STA $C000
        INX
        CPX #2
        BNE pr
        LDY #3
rd:     LDA tab-1,Y
        STA $C001
        DEY
        BNE rd
        RTS
prev:   .byte 7,8
tab:    .byte 1,2,3
pad:    .byte 9,9
end:
"""
#: An index the song loads runs across a neighbour table the code starts one above its base.
SPLIT = """
init:   LDA #0
        STA cnt
        RTS
play:   LDY cnt
        LDX seq,Y
rd:     LDA tab,X
        STA $C000
        LDA cnt
        AND #1
        TAY
        INY
nb:     LDA next-1,Y
        STA $C001
        LDY cnt
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
cnt:    .byte 0
seq:    .byte 0,4,2
tab:    .byte 1,2,3
next:   .byte 4,5
pad:    .byte 9
end:
"""
#: An index the song loads bounds the table its values reach.
FLOW = """
init:   LDA #0
        STA cnt
        RTS
play:   LDY cnt
        LDX seq,Y
rd:     LDA tab,X
        STA $C000
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
cnt:    .byte 0
seq:    .byte 0,2,1
tab:    .byte 1,2,3
pad:    .byte 9,9,9,9
end:
"""
#: A cursor the song steps from 0 to 2 indexes a table through a routine called twice, past
#: one ``INY``: the routine keeps ``Y``, so each call's index is its caller's.
CALLED = """
init:   LDA #0
        STA cnt
        RTS
play:   LDY cnt
        JSR get
        INY
        JSR get
        LDY cnt
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
get:
rd:     LDA tab,Y
        STA $C000
        RTS
cnt:    .byte 0
tab:    .byte 1,2,3,4
pad:    .byte 9,9,9,9
end:
"""
#: Records of three bytes, two fields read, the last record cut by the next table.
RECORD = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX cnt
f0:     LDA rec,X
        STA $C000
f1:     LDA rec+1,X
        STA $C001
        TXA
        CLC
        ADC #3
        CMP #9
        BNE keep
        LDA #0
keep:   STA cnt
        LDY #0
nx:     LDA nxt,Y
        STA $C002
        RTS
cnt:    .byte 0
rec:    .byte 1,2,0,3,4,0,5,6
nxt:    .byte 7
end:
"""


def replays(tmp_path, img, labels, c, info, sites=()):
    """Whether ``c`` replays against the original from both start states, each difference
    one of the accepted extent ``sites``."""
    for got in attributed(tmp_path, img, labels, c, info):
        if set(got.hits) != {labels[n] for n in sites} or not explained(got):
            return False
    return True


def test_a_table_the_run_reads_one_entry_of_spans_its_code_range(prefix, tmp_path):
    """A selector the song holds masked to two bits: the run reads one entry, the code four,
    and the table holds all four (``range``), the byte after it its own."""
    lay, lb = layout_of(REACH, ("init", "play"))
    o = object_at(lay, lb["tab"])
    assert (o["end"], o["proof"]["kind"]) == (lb["pad"], "range")
    assert lay.site[(lb["rd"], False)]["ix"] == {3} and not lay.overruns()
    labels, img, _, (c, _, info) = both(prefix, REACH)
    assert replays(tmp_path, img, labels, c, info)


def test_a_table_starts_at_its_base_where_the_run_reads_it_from_its_second_entry(prefix, tmp_path):
    """A counter wrapping from one never reads the first entry the code indexes from: the
    table starts at its base (``base``) and its index's value flow ends it."""
    lay, lb = layout_of(LATE, ("init", "play"))
    o = object_at(lay, lb["tab"])
    assert min(lay.site[(lb["rd"], False)]["ix"]) == 1
    assert (o["begin"]["kind"], o["end"], o["proof"]["kind"]) == ("base", lb["pad"], "flow")
    labels, img, _, (c, _, info) = both(prefix, LATE)
    assert replays(tmp_path, img, labels, c, info)


def test_a_read_below_its_base_starts_the_table_where_the_code_range_does(prefix, tmp_path):
    """``tab-1,Y`` over one to three starts its table at ``tab`` (``range``), which ends the
    table before it there (``anchor``)."""
    lay, lb = layout_of(EARLY, ("init", "play"))
    prev, tab = object_at(lay, lb["prev"]), object_at(lay, lb["tab"])
    assert (prev["end"], prev["proof"]["kind"]) == (lb["tab"], "anchor")
    assert (tab["begin"]["kind"], tab["end"]) == ("range", lb["pad"])
    assert lay.counts()["begin_range"] == 1 and not lay.overruns()
    labels, img, _, (c, _, info) = both(prefix, EARLY)
    assert replays(tmp_path, img, labels, c, info)


def test_a_table_the_code_starts_splits_a_neighbour_read_across_it(prefix, tmp_path):
    """An index the song loads reads across a neighbour the code starts one above its base:
    the two are objects of their own, the read past the first reading on into the
    neighbour's bytes, as far as the values the song's sequence holds reach."""
    lay, lb = layout_of(SPLIT, ("init", "play"))
    tab, nxt = object_at(lay, lb["tab"]), object_at(lay, lb["next"])
    assert (tab["end"], tab["proof"]["kind"], nxt["begin"]["kind"]) == (
        lb["next"],
        "anchor",
        "range",
    )
    [r] = lay.overruns()
    assert (r.pc, r.past, r.reach) == (lb["rd"], [lb["next"] + 1], lb["next"] + 2)
    labels, img, _, (c, _, info) = both(prefix, SPLIT)
    assert replays(tmp_path, img, labels, c, info)


def test_an_index_the_song_loads_is_bounded_by_the_values_it_loads(prefix, tmp_path):
    """An index loaded from the song's sequence, every byte to the code, takes the values the
    sequence holds: they end its table (``flow``), and the lift's ``.h`` gives that length."""
    lay, lb = layout_of(FLOW, ("init", "play"))
    o = object_at(lay, lb["tab"])
    assert (o["end"], o["proof"]["kind"]) == (lb["pad"], "flow")
    assert lay.values((lb["rd"], False)) == list(range(256))
    assert lay.values((lb["rd"], False), flow=True) == [0, 1, 2]
    assert not lay.disagree and lay.counts()["flow"] == 1
    labels, img, _, (c, _, info) = both(prefix, FLOW)
    assert replays(tmp_path, img, labels, c, info)


def test_a_routine_called_with_its_callers_index_takes_each_callers_values():
    """The value flow returns from a call the caller's registers the routine never writes, so
    an index stepped between two calls of a routine stays the song's cursor and one past it."""
    lay, lb = layout_of(CALLED, ("init", "play"))
    assert lay.values((lb["rd"], False), flow=True) == [0, 1, 2, 3]
    g = lay.P.graph.called()
    assert g.maydef == {lb["get"]: {0}} and lb["get"] + 6 in g.rets
    assert lay.reach((lb["rd"], False)) == lb["pad"]


#: A routine that pulls its return address and pushes another's: its ``RTS`` jumps.
JUMPS = """
play:   JSR sub
        LDX #1
        JMP rd
sub:    PLA
        PLA
        LDA #HI
        PHA
        LDA #LO
        PHA
        RTS
tgt:    LDX #2
rd:     LDA tab,X
        STA $C000
        RTS
tab:    .byte 1,2,3
end:
"""


def test_a_return_the_runs_take_elsewhere_keeps_its_edges():
    """A routine whose return the runs take to no return node of its callers (it pushed
    another address) is no call: its call and return stay the runs' edges."""
    lb = T.assemble(JUMPS.replace("HI", "0").replace("LO", "0"))[1]
    src = JUMPS.replace("HI", f"${(lb['tgt'] - 1) >> 8:02X}")
    src = src.replace("LO", f"${(lb['tgt'] - 1) & 0xFF:02X}")
    lay, lb = layout_of(src)
    g = lay.P.graph.called()
    assert not g.calls and not g.rets and g.succ[lb["tgt"] - 1] == [lb["tgt"]]
    assert lay.values((lb["rd"], False), flow=True) == [2]


def test_a_record_the_next_table_cuts_keeps_its_fields_before_it(prefix, tmp_path):
    """Records of three bytes, two fields read, end at the next table's start inside the
    last record, and neither field reads past it."""
    lay, lb = layout_of(RECORD, ("init", "play"))
    o = object_at(lay, lb["rec"])
    assert (o["end"], o["proof"]["kind"]) == (lb["nxt"], "anchor")
    [t] = [lay.tables[j] for j in o["tables"]]
    assert t.stride == 3
    assert not lay.overruns() and not o["entries"]
    labels, img, _, (c, _, info) = both(prefix, RECORD)
    assert replays(tmp_path, img, labels, c, info)


#: A row cursor's entry the song holds picks the row: a negative one sends play to row zero.
PATH = """
init:   LDA #0
        STA cnt
        RTS
play:   LDY cnt
        LDA sel,Y
        TAX
        BPL rd
        LDY #0
rd:     LDA tab,Y
        STA $C000
        STX $C001
        LDY cnt
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
cnt:    .byte 0
sel:    .byte 0,1,$80
tab:    .byte 1,2,3
pad:    .byte 9
end:
"""


def test_a_branch_on_a_loaded_entry_keeps_the_indexes_whose_entries_take_it(prefix, tmp_path):
    """A branch on an entry loaded by the row cursor keeps the rows whose entries take its
    edge: past it the cursor reads the table only at rows of positive entries, so the value
    flow ends the table before the row the negative entry sends elsewhere."""
    lay, lb = layout_of(PATH, ("init", "play"))
    assert lay.values((lb["rd"], False), flow=True) == [0, 1]
    o = object_at(lay, lb["tab"])
    assert (o["end"], o["proof"]["kind"]) == (lb["tab"] + 2, "flow")
    labels, img, _, (c, _, info) = both(prefix, PATH)
    assert replays(tmp_path, img, labels, c, info)


@pytest.mark.parametrize("module", ["deity_informant.masks", "deity_informant.extents"])
def test_imports_first(module):
    """Each module imports first in a fresh interpreter: extents and masks form no cycle."""
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True)


def test_a_table_past_one_its_object_does_not_hold_is_its_own_object():
    """A table's value flow running through the first of two parallel arrays into the second
    holds the first and stops at the second, its partner: the table past them is no table of
    its object, each object holding its tables' bytes."""
    lay, lb = layout_of(ACROSS, ("init", "play"))
    got = {o["start"]: [lay.tables[j].start for j in o["tables"]] for o in lay.objects}
    assert got == {lb["t"]: [lb["t"], lb["alo"]], lb["ahi"]: [lb["ahi"]], lb["u"]: [lb["u"]]}
    for o in lay.objects:
        assert all(o["start"] <= lay.tables[j].start < o["end"] for j in o["tables"])

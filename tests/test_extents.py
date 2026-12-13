"""Table extents (``docs/extents.md``): each indexed table's end proven from certified run facts
(parallel arrays of an index family, contradicting uses, loop bounds), block sweeps, and the lift
reading a table's last valid entry past its end and making no store past it."""

import re
import subprocess
import sys

import pytest

import cgenplay
import test_cgen as T
from test_certified import both, proof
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
#: A table of low bytes read one past its end, into a byte play sends as a high byte.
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


def bounded(body, info, pattern, n):
    """Whether ``pattern`` (a regex with a group naming a ``.h`` bound) matches ``body`` and
    every header of ``info`` defines that bound as ``n``: the bounds are song data, named."""
    m = re.search(pattern, body)
    return bool(m) and all(
        re.search(rf"#define {m[1]} 0x{n:02X}\b", h) for h in info["headers"].values()
    )


#: A read clamped to its table's last entry, the bound's name its group.
LAST = r"table\d+\[upto\(.+, (\w+_LAST\w*)\)\]"


def names(a):
    """The device register at ``a``: a word's halves at $C000 and $C001."""
    return {0xC000: Named("V_LO", None, 0xC000), 0xC001: Named("V_HI", None, 0xC001)}.get(a)


def layout_of(src, entries=("play",)):
    """``(Layout, labels)`` of ``src``'s certified runs."""
    img, labels, _ = T.assemble(src)
    facts, _ = proof(img, labels, entries, accs=[0])
    return extents.layout(facts, [bytes(img)], [labels["play"]], [T.W.IO], names), labels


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
    """Two arrays one counter indexes are parallel: the first ends at the second's start, the
    second after as many entries; a read past either takes its own last entry."""
    lay, lb = layout_of(PARALLEL, ("init", "play"))
    lo, hi = object_at(lay, lb["alo"]), object_at(lay, lb["ahi"])
    assert (lo["end"], hi["end"]) == (lb["ahi"], lb["ahi"] + 3)
    assert lo["proof"]["kind"] == hi["proof"]["kind"] == "parallel"
    over = {(r.pc, r.store): (r.past, r.last) for r in lay.overruns()}
    assert over == {
        (lb["lo"], False): ([lb["ahi"]], lb["alo"] + 2),
        (lb["hi"], False): ([lb["pad"]], lb["ahi"] + 2),
    }
    assert lay.extent(lb["lo"], False) == (lb["alo"], lb["ahi"], 1, lb["alo"] + 2, lb["alo"])
    assert lay.counts()["parallel"] == 2 and lay.counts()["overruns"] == 2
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


def test_a_use_of_another_kind_ends_a_table():
    """A byte a low-byte table's read reaches that play sends as a high byte ends the table
    there: its read past takes the last low byte."""
    lay, lb = layout_of(TYPED)
    o = object_at(lay, lb["lo"])
    assert o["end"] == lb["hi"] and o["proof"]["kind"] == "type"
    assert "V_HI" in o["proof"]["detail"] and "V_LO" in o["proof"]["detail"]
    [r] = lay.overruns()
    assert (r.pc, r.past, r.last) == (lb["rd"], [lb["hi"]], lb["lo"] + 2)
    assert r.json()["extent"] == [lb["lo"], lb["hi"] - 1]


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


def test_the_lift_reads_the_last_entry_and_makes_no_store_past_an_array(prefix, tmp_path):
    """With the facts, each array is an object of its proven length; a read past the first
    takes its last entry and a store past the second is none, as ``info["overruns"]`` names
    them, and both states replay against the reference that applies them."""
    labels, img, _, (c, _, info) = both(prefix, STORES)
    body = T.body_of(c, "play")
    assert bounded(body, info, LAST, 2)
    assert bounded(body, info, r"if \(.+? < (\w+_END\w*)\) \{\s*array\d+\[", 3)
    sites = {o["pc"]: o for o in info["overruns"]}
    src, dst = labels["src"], labels["dst"]
    assert sites[labels["rd"]]["ok"] == [[src, src + 2]]
    assert sites[labels["rd"]]["last"] == [[src + 2, 1]]
    assert sites[labels["wr"]]["ok"] == [[dst, dst + 2]] and "last" not in sites[labels["wr"]]
    ext = info["extents"]
    assert ext["counts"]["enforced"] == 2 and not ext["unenforced"]
    for h in info["headers"].values():
        assert re.search(r"#define array\d+_LEN 3\b", h)
    for got in attributed(tmp_path, img, labels, c, info):
        assert got.hits == {labels["rd"]: 4, labels["wr"]: 4} and explained(got)
        assert got.differ and all(n >= 4 for n, _ in got.differ)


def test_an_overrun_read_of_a_constant_table_takes_its_last_entry(prefix, tmp_path):
    """A read-only table read past its parallel neighbour's start, a base the code names, is
    ``table<n>`` read at its last entry there; the neighbour read past its end, where the
    code names no base, reads on as the original does. Both states replay against the
    reference applying the site."""
    labels, img, _, (c, _, info) = both(prefix, PARALLEL)
    assert bounded(T.body_of(c, "play"), info, LAST, 2)
    assert {o["pc"] for o in info["overruns"] if o.get("extent", True)} >= {labels["lo"]}
    assert info["extents"]["counts"]["parallel"] == 2
    for got in attributed(tmp_path, img, labels, c, info):
        assert set(got.hits) == {labels["lo"]} and explained(got)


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
    value stored: the reload is made, past the array its last entry, and the translation
    makes what the original does with the sites' rules, each difference from the original
    one of theirs from the call the original first overruns: the byte past the array the
    original overwrote differs from then on."""
    labels, img, _, (c, _, info) = both(prefix, RELOAD)
    body = T.body_of(c, "play")
    assert bounded(body, info, r"if \(.+? < (\w+_END\w*)\) \{\s*array\d+\[", 3)
    assert bounded(body, info, r"array\d+\[upto\(.+, (\w+_LAST\w*)\)\]", 2)
    sites = {o["pc"] for o in harness.accepted(info)}
    assert {labels["rd"], labels["wr"], labels["re"]} <= sites
    for got in attributed(tmp_path, img, labels, c, info):
        assert got.hits == {labels["rd"]: 4, labels["wr"]: 4, labels["re"]: 4}
        assert got.differ[0] == (4, [0xC000, 0xC001, 0xC002]) and explained(got)
        assert all(d == [0xC001] for n, d in got.differ[1:] if n % 4 != 0)
        assert got.by_site[(4, 0xC000)] == sorted([labels["wr"], labels["re"]])
        assert got.by_site[(4, 0xC001)] == [labels["wr"]]
        assert got.by_site[(4, 0xC002)] == [labels["rd"]] and not got.joint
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
    table it reads: a guard proof where no other ends it and the guard meets its reach."""
    lay, lb = layout_of(GUARDED)
    got = extents.guards(lay.P)
    assert got[(lb["gd"], False)][0] == 3 and got[(lb["mk"], False)][0] == 2
    assert "compares X with #$03" in got[(lb["gd"], False)][1]
    assert object_at(lay, lb["two"])["proof"]["kind"] == "guard"
    assert lay.counts()["guard"] >= 1 and lay.counts()["disagreements"] == 0


def test_a_guard_allowing_past_a_proven_end_is_a_disagreement():
    """A masked index allowing entries past an end another proof gives is reported, not
    chosen between."""
    src = TYPED.replace(
        "rd:     LDA lo,X", "        TXA\n        AND #7\n        TAX\nrd:     LDA lo,X"
    )
    lay, lb = layout_of(src)
    [d] = lay.json()["disagreements"]
    assert (d["proof"], d["end"], d["guard"]) == ("type", lb["hi"], lb["lo"] + 8)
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


@pytest.mark.parametrize("module", ["deity_informant.masks", "deity_informant.extents"])
def test_imports_first(module):
    """Each module imports first in a fresh interpreter: extents and masks form no cycle."""
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True)

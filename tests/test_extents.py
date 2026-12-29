"""Lifts over table extents (darc-cyty's ``docs/extents.md``): the lift reading a table on past
its end as the original does, making every store of the runs, and none past the end of a declared
table, each translation replayed against the original."""

# pylint: disable=unbalanced-tuple-unpacking

import re

import pytest

import cgenplay
import test_cgen as T
from test_certified import both, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import harness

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
#: Play reads a table past the neighbour that ends it and the program, where init stores an
#: entry: no run reads the bytes between.
APART = """
init:   LDA #0
        STA cnt
        LDA #$77
        STA tab+9
        RTS
play:   LDX cnt
rd:     LDA tab,X
        STA $C000
        CPX #3
        BCS far
        LDA nxt,X
        STA $C001
far:    INX
        CPX #3
        BNE more
        LDX #9
more:   CPX #10
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
tab:    .byte 1,2,3
nxt:    .byte 4,5,6
end:
"""
#: Play stores the entries of a table and of the neighbour that ends it, then reads the table past
#: both, at an opcode of the code there.
CODED = """
init:   LDA #0
        STA cnt
        RTS
tab:    .byte 1,2,3
nxt:    .byte 4,5,6
play:   LDX cnt
        CPX #3
        BCS far
        TXA
        STA tab,X
        STA nxt,X
        JSR send
        JMP step
far:    JSR send
        STX $C002
step:   INX
        CPX #3
        BNE more
        LDX #11
more:   CPX #12
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
send:   LDA tab,X
        STA $C000
        LDA nxt
        STA $C003
        RTS
cnt:    .byte 0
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


#: A plain read of a table, the view's name its group: with ``bounded``'s suffix
#: ``_OVERRUN``, the first of its overrun entries.
OVER = r"\b(table\d+)\[cursor_cell0\]"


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


def short_dst(lb):
    """The two arrays of STORES or RELOAD declared, the second one entry short of its stores."""
    return {
        "tables": {
            "tables": [
                {"start": lb["src"], "end": lb["dst"]},
                {"start": lb["dst"], "end": lb["after"]},
            ]
        }
    }


def test_every_store_of_the_runs_is_made(prefix, tmp_path):
    """The array a counter stores past its family's domain holds the entry it stores there: the
    store is plain, no site is a rule, and both states replay exactly as the original."""
    labels, img, _, (c, _, info) = both(prefix, STORES)
    assert re.search(r"\n  latch0\[.+\] = ", T.body_of(c, "play")) and "_END" not in c
    assert not info["overruns"] and info["extents"]["counts"]["entries_variable"] == 1
    assert all(re.search(r"#define latch0_LEN 4\b", h) for h in info["headers"].values())
    assert replays(tmp_path, img, labels, c, info)


def test_no_store_is_made_past_a_declared_array(prefix, tmp_path):
    """Over declared arrays a read past the first reads its overrun entry, the second's first
    byte, plainly as the original does, and a store past the second is none, the one site
    ``info["overruns"]`` names; both states replay against the original, every difference the
    store's from its first overrun."""
    labels, img, (c, _, info) = translated(prefix, STORES, short_dst)
    body = T.body_of(c, "play")
    assert bounded(body, info, OVER, 3, "_OVERRUN") and "upto" not in c
    assert bounded(body, info, r"if \(.+? < (latch0_END)\) \{\s*latch0\[", 3)
    sites = {o["pc"]: o for o in info["overruns"]}
    dst = labels["dst"]
    assert set(sites) == {labels["wr"]} and sites[labels["wr"]]["ok"] == [[dst, dst + 2]]
    ext = info["extents"]
    assert ext["counts"]["enforced"] == 2 and not ext["unenforced"]
    assert ext["counts"]["entries_variable"] == 1
    for h in info["headers"].values():
        assert re.search(r"#define latch0_LEN 3\b", h)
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


def test_a_read_past_bytes_no_run_takes_reads_one_array(prefix, tmp_path):
    """An overrun entry past the program's end, with bytes between that nothing reads, is in the
    array of the table's entries, read plainly at its place: both states replay exactly."""
    labels, img, _, (c, _, info) = both(prefix, APART)
    assert bounded(T.body_of(c, "play"), info, r"\b(table0)\[cursor_state0\]", 3, "_OVERRUN")
    for h in info["headers"].values():
        assert re.search(r"#define table0_LEN 10\b", h)
        length = int(re.search(r"#define C0_LEN (\d+)", h)[1])
        assert length >= labels["tab"] + 10 - int(re.search(r"#define C0_ORG 0x(\w+)", h)[1], 16)
    assert replays(tmp_path, img, labels, c, info)


def test_a_view_is_in_the_array_holding_all_its_sites_read(prefix, tmp_path):
    """A table stored at one site and read at a later one past its region, into the code, is a
    view of the array holding both: both states replay exactly as the original."""
    labels, img, _, (c, _, info) = both(prefix, CODED)
    for h in info["headers"].values():
        assert re.search(r"#define copy_latch0_LEN 12\b", h) and re.search(
            r"#define C0_LEN 12\b", h
        )
    assert replays(tmp_path, img, labels, c, info)


def test_the_accepted_overruns_are_the_extents():
    """Of the overrun sites those of proven table extents are accepted."""
    info = {"overruns": [{"pc": 1, "extent": True}, {"pc": 2}]}
    assert harness.accepted(info) == [{"pc": 1, "extent": True}]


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
    """A store past its declared array is none, so a reload of its address reads memory, not the
    value stored: the reload is made, past the array the byte the original holds there,
    and the translation makes what the original does with the store's rule, each difference
    from the original the store's from the call the original first overruns: the byte past
    the array the original overwrote differs from then on."""
    labels, img, (c, _, info) = translated(prefix, RELOAD, short_dst)
    body = T.body_of(c, "play")
    assert bounded(body, info, r"if \(.+? < (copy_latch0_END)\) \{\s*copy_latch0\[", 3)
    assert "upto" not in c
    assert {o["pc"] for o in harness.accepted(info)} == {labels["wr"]}
    for got in attributed(tmp_path, img, labels, c, info):
        assert got.hits == {labels["wr"]: 4}
        assert got.differ[0] == (4, [0xC000, 0xC001]) and explained(got)
        assert all(d == [0xC001] for n, d in got.differ[1:] if n % 4 != 0)
        assert got.by_site[(4, 0xC000)] == got.by_site[(4, 0xC001)] == [labels["wr"]]
        assert not got.joint
        assert got.report()["hits"] == {str(pc): 4 for pc in sorted(got.hits)}


def test_the_command_line_replays_a_table_stored_past_its_domain(prefix, tmp_path, capsys):
    """``tools/cgenplay.py --proof`` replays a translation over detected tables exactly."""
    img, labels, loaded = T.assemble(RELOAD)
    assert prefix is not None
    (tmp_path / "p.bin").write_bytes(bytes(img[loaded[0] : loaded[1]]))
    args = [str(tmp_path / "p.bin"), "--org", hex(loaded[0]), "--volatile", "0xC000-0xC100"]
    args += ["--entry", f"{labels['init']}:init", "--entry", f"{labels['play']}:play"]
    args += ["--init", "init", "--proof", "--calls", "init:0,play:0*9"]
    assert cgenplay.main([*args, "-o", str(tmp_path / "play")]) == 0
    out = capsys.readouterr().out
    assert "10 calls identical to the reference" in out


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


@pytest.mark.parametrize(
    "src",
    [REACH, LATE, EARLY, SPLIT, FLOW, RECORD, PATH],
    ids=["reach", "late", "early", "split", "flow", "record", "path"],
)
def test_a_lift_over_the_detected_tables_replays_as_the_original(prefix, tmp_path, src):
    """Lifted over the tables detection proves (a selector's code range, a counter starting
    past the base, a read below the base, a read split across a neighbour, an index the song
    loads, records the next table cuts, a branch on a loaded entry), both start states replay
    exactly as the original."""
    labels, img, _, (c, _, info) = both(prefix, src)
    assert replays(tmp_path, img, labels, c, info)

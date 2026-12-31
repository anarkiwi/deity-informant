"""Verify table extents against certified accesses and compiled replays."""

import pytest

import cgenplay
import test_cgen as T
from test_certified import lifted, plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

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


def test_the_command_line_replays_a_table_stored_past_its_domain(prefix, tmp_path, capsys):
    """``tools/cgenplay.py --proof`` replays a translation over detected tables exactly."""
    img, labels, loaded = T.assemble(RELOAD)
    assert prefix is not None
    (tmp_path / "p.bin").write_bytes(bytes(img[loaded[0] : loaded[1]]))
    args = [str(tmp_path / "p.bin"), "--org", hex(loaded[0]), "--volatile", "0xC000-0xC100"]
    args += ["--entry", f"{labels['init']}:init", "--entry", f"{labels['play']}:play"]
    args += ["--init", "init", "--playroutine-iterator", "--proof", "--calls", "init:0,play:0*9"]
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
    [STORES, RELOAD, PARALLEL, APART, CODED, REACH, LATE, EARLY, SPLIT, FLOW, RECORD, PATH],
    ids=[
        "stores",
        "reload",
        "parallel",
        "apart",
        "coded",
        "reach",
        "late",
        "early",
        "split",
        "flow",
        "record",
        "path",
    ],
)
def test_detected_table_replay(prefix, tmp_path, src):
    """Exercise both initialized states, including reads of neighboring data and code."""
    labels, img, *out = translated(prefix, src, {})
    c, _, info = out[0]
    assert set(info["headers"]) == {0, 1}
    plays(tmp_path, img, labels, c, info, 9)


@pytest.mark.parametrize("src", [STORES, RELOAD], ids=["stores", "reload"])
def test_short_declaration_preserves_certified_store(prefix, tmp_path, src):
    """The declaration stops before the last store. Its byte remains observable on replay."""
    _, lb, _ = T.assemble(src)
    tables = {
        "tables": [
            {"start": lb["src"], "end": lb["dst"]},
            {"start": lb["dst"], "end": lb["after"]},
        ]
    }
    program, _ = lifted(src, tables=tables)
    assert program.proof.accesses[lb["wr"], True] == set(range(lb["dst"], lb["after"] + 1))
    expected = {
        (lb["rd"], False): [lb["dst"]],
        (lb["wr"], True): [lb["after"]],
    }
    if src == RELOAD:
        expected[lb["re"], False] = [lb["after"]]
    assert {(r.pc, r.store): r.past for r in program.extents.overruns()} == expected
    labels, img, *out = translated(prefix, src, {"tables": tables})
    c, _, info = out[0]
    assert any(lo <= lb["dst"] and lb["after"] <= hi for lo, hi in info["memory"].values())
    plays(tmp_path, img, labels, c, info, 9)


def test_proven_gap_between_entries():
    program, lb = lifted(APART)
    tab = lb["tab"]
    assert program.proof.accesses[lb["rd"], False] == {tab, tab + 1, tab + 2, tab + 9}

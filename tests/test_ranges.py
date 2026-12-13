"""Index ranges from the code (``docs/extents.md``, *Index ranges*): each kind of definition an
index takes its range from, the clamps the lift drops where the range keeps an access inside its
table and keeps where it does not, and the runs checking the ranges."""

import pytest
from jennings import isa

import test_cgen as T
import test_extents as TE
from test_certified import lifted, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import ranges

pytestmark = T.pytestmark

#: Init and the head of play: a counter play steps each call, wrapping past two.
HEAD = """
init:   AND #1
        STA cnt
        RTS
play:   LDX cnt
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX cnt
"""
#: The tail: the table and the next one, which the code reads by name.
TAIL = """
        LDA nxt
        STA $C011
        RTS
cnt:    .byte 0
tab:    .byte 1,2,3,4
nxt:    .byte 5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26
end:
"""

#: Per kind of definition, the body reading ``tab`` at ``site`` and the index values it takes.
KINDS = {
    "count-up": (
        """
        LDX #0
site:   LDA tab,X
        STA $C010
        INX
        CPX #4
        BNE site
""",
        (0, 1, 2, 3),
    ),
    "count-below": (
        """
        LDY #0
site:   LDA tab,Y
        STA $C010
        INY
        CPY #3
        BCC site
""",
        (0, 1, 2),
    ),
    "dex-bpl": (
        """
        LDX #3
site:   LDA tab,X
        STA $C010
        DEX
        BPL site
""",
        (0, 1, 2, 3),
    ),
    "dey-bne": (
        """
        LDY #3
site:   LDA tab,Y
        STA $C010
        DEY
        BNE site
""",
        (1, 2, 3),
    ),
    "mask": (
        """
        LDA cnt
        AND #3
        TAY
site:   LDA tab,Y
        STA $C010
""",
        (0, 1, 2, 3),
    ),
    "shifts": (
        """
        LDA cnt
        LSR A
        LSR A
        LSR A
        LSR A
        LSR A
        LSR A
        TAX
site:   LDA tab,X
        STA $C010
""",
        (0, 1, 2, 3),
    ),
    "decimal": (
        """
        SED
        LDA #$09
        CLC
        ADC #$01
        CLD
        AND #$0F
        TAX
site:   LDA tab,X
        STA $C010
""",
        (0,),
    ),
    "shifted-memory": (
        """
        LDA #1
        STA $10
        ASL $10
        LDY $10
site:   LDA tab,Y
        STA $C010
""",
        (2,),
    ),
    "sbx": (
        """
        LDA cnt
        AND #1
        TAX
        .byte $CB,$FF
site:   LDA tab,X
        STA $C010
""",
        (1, 2),
    ),
    "lxa": (
        """
        LDA #2
        .byte $AB,2
site:   LDA tab,X
        STA $C010
""",
        (2,),
    ),
    "callee-compare": (
        """
        JMP go
chk:    LDY tab+1
        CPY #4
        RTS
go:     JSR chk
        BCS skip
site:   LDA tab,Y
        STA $C010
skip:
""",
        (0, 1, 2, 3),
    ),
    "transfers": (
        """
        LDY #2
        TYA
        TAX
        TXA
        TAY
site:   LDA tab,Y
        STA $C010
""",
        (2,),
    ),
}


def program(body):
    """A program reading ``tab`` as ``body`` does."""
    return HEAD + body + TAIL


def clamps(c):
    """Whether ``c`` clamps a read or guards a store."""
    return "upto(" in c or "_END" in c


def site_range(info, pc, store=False):
    """The code's range of the access at ``pc`` in ``info["extents"]``."""
    [r] = [r for r in info["extents"]["ranges"] if r["pc"] == pc and r["store"] == store]
    return r


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_an_index_the_code_bounds_inside_its_table_reads_it_plainly(prefix, tmp_path, kind):
    """A read whose index each kind of definition keeps inside its table (decimal adds, shifted
    memory, the undocumented opcodes and a callee's compare among them) reads it with a plain
    index, the range and its reasons in ``info["extents"]``; it replays against the original."""
    body, want = KINDS[kind]
    labels, img, (c, _, info) = translated(prefix, program(body), {})
    got = site_range(info, labels["site"])
    assert (got["lo"], got["hi"], got["count"]) == (want[0], want[-1], len(want))
    assert got["why"] and not clamps(c)
    assert info["extents"]["counts"]["contradicted"] == 0
    for r in TE.attributed(tmp_path, img, labels, c, info):
        assert not r.hits and not r.differ


#: A routine called once per voice, its index stepped by seven: the code names voice one's byte.
VOICES = """
init:   RTS
play:   LDX #0
next:   JSR voice
        TXA
        CLC
        ADC #7
        TAX
        CPX #21
        BNE next
        LDA rec+7
        STA $C012
        LDA nxt
        STA $C011
        RTS
voice:  LDA rec+1,X
site:   STA rec,X
        STA $C010
        RTS
rec:    .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21
nxt:    .byte 5
end:
"""


def test_a_stepped_voice_index_through_a_call_indexes_its_records_plainly(prefix, tmp_path):
    """An index stepped by seven from zero around a loop calling the routine indexing by it is
    one of three records there, the call leaving it as the lift's summary says: the store and
    read are plain, though the code names the next record's first byte."""
    labels, img, (c, _, info) = translated(prefix, VOICES, {})
    st = site_range(info, labels["site"], True)
    assert (st["lo"], st["hi"], st["count"], st["stride"]) == (0, 14, 3, 7)
    assert not clamps(c)
    for r in TE.attributed(tmp_path, img, labels, c, info):
        assert not r.hits and not r.differ


#: PARALLEL's first read indexed by its counter from memory on one path, a constant on the other.
JOINED = TE.PARALLEL.replace(
    "lo:     LDA alo,X", "        LDA cnt\n        BNE lo\n        LDX #0\nlo:     LDA alo,X"
)


def test_a_join_with_an_index_from_memory_keeps_the_clamp(prefix, tmp_path):
    """Where one definition reaching the read is the counter play loads from memory, the range
    is every byte and the read stays clamped, a plain read into its table's overrun entry
    the value flow reaches, replaying exactly as the original."""
    labels, img, (c, _, info) = translated(prefix, JOINED, {})
    assert site_range(info, labels["lo"])["count"] == 256
    assert TE.bounded(T.body_of(c, "play"), info, TE.OVER, 3, "_OVERRUN")
    assert info["extents"]["counts"]["clamped"] >= 1
    for r in TE.attributed(tmp_path, img, labels, c, info):
        assert not r.hits and not r.differ


def test_a_run_outside_a_range_is_a_contradiction():
    """The runs check the code's ranges: a site some run indexes outside its range is
    ``contradicted``, its range kept for diagnosis."""
    lay, lb = TE.layout_of(TE.PARALLEL, ("init", "play"))
    lay.code_ranges({lb["lo"]: ranges.Range((0,), ("given",))})
    out = lay.json()
    assert out["contradicted"] == [{"site": f"R${lb['lo']:04X}", "outside": [1, 2, 3]}]
    assert out["counts"]["contradicted"] == 1 and out["counts"]["ranged"] == 1


#: A path the runs never take sets the index to two.
UNTAKEN = """
init:   RTS
play:   LDX #0
        LDA flag
        BEQ site
        LDX #2
site:   LDA tab,X
        STA $C010
        RTS
flag:   .byte 0
tab:    .byte 1,2,3,4
end:
"""


def test_a_layout_s_code_ranges_are_the_lift_s():
    """A layout's one code range per site is the lift's (``Program.ranges``), over every path
    of the code: a value only an untaken path gives is in it, though the runs' value flow, from
    the executed edges, has only the taken path's."""
    p, lb = lifted(UNTAKEN)
    lay = p.extents
    assert lay.code == p.ranges and lay.code[lb["site"]].values == (0, 2)
    [r] = [r for r in lay.json()["ranges"] if r["pc"] == lb["site"]]
    assert (r["lo"], r["hi"], r["count"]) == (0, 2, 2)
    assert lay.flowed[lb["site"]].values == (0,) and lay.json()["contradicted"] == []


def code_of(src, entry="play", stop="data", patched=()):
    """``(Code, labels)`` of ``src``'s instructions from ``entry`` up to ``stop``, decoded in
    order, every byte but those at labels ``patched`` constant."""
    img, labels, _ = T.assemble(src)
    starts, pc = [], labels[entry]
    while pc < labels[stop]:
        starts.append(pc)
        pc += isa.MODE_LEN[isa.OPCODES[img[pc]][1]]
    constant = set(range(0x10000)) - {labels[p] for p in patched}
    code = ranges.of_lift(img, starts, constant, {}, {}, [], [labels[entry]])
    return code, labels


def values_at(src, **kw):
    """The index values of the read at ``site`` of ``src``."""
    code, labels = code_of(src, **kw)
    return ranges.index_ranges(code)[labels["site"]].values


@pytest.mark.parametrize(
    "body,want",
    [
        ("LDA #5\n CLC\n ADC #3\n TAX", [8]),
        ("LDA #5\n SEC\n SBC #3\n TAX", [2]),
        ("LDA #5\n ADC #3\n TAX", [8, 9]),
        ("LDA #$81\n SEC\n ROL A\n TAX", [3]),
        ("LDA #2\n SEC\n ROR A\n TAX", [0x81]),
        ("LDA #$81\n ASL A\n LDA #0\n ROL A\n TAX", [1]),
        ("LDA #6\n PHA\n LDA #0\n PLA\n TAX", [6]),
        ("LDA $C000\n ORA #$F0\n EOR #$0F\n TAX", range(0xF0, 0x100)),
        ("LDA $C000\n AND $C001\n AND #$0F\n TAX", range(0x10)),
        (".byte $0B,$83\n TAX", [0, 1, 2, 3, 0x80, 0x81, 0x82, 0x83]),
        (".byte $4B,$07\n TAX", [0, 1, 2, 3]),
        ("LDA #9\n STA $10\n LDA #0\n .byte $A7,$10", [9]),
        ("LDX #4\n STX $10\n LDX #0\n INC $10\n LDX $10", [5]),
        ("LDX #4\n STX $10\n DEC $10\n LDY #1\n STA $0E,Y\n LDX $10", [3]),
        ("LDX $C000\n CPX #$80\n BCS out", range(0x80)),
        ("LDX $C000\n BMI out", range(0x80)),
        ("LDX $C000\n CPX #$10\n BPL out", [*range(0x10), *range(0x90, 0x100)]),
        ("LDX $C000\n CPX #4\n BEQ out\n CPX #3\n BNE out", [3]),
        ("LDX $C000\n BNE out", [0]),
        ("LDA $C000\n LSR A\n BCC out\n LDA #0\n ADC #0\n TAX", [1]),
        ("LDX #4\n STX $10\n ASL $10\n LDX $10", [8]),
        ("SED\n LDA #1\n ADC #1\n TAX", [2, 3]),
        ("SED\n LDA #9\n CLC\n ADC #1\n TAX", [0x10]),
        ("LDX #1\n .byte $CB,0", [0, 1]),
        ("LDX #1\n .byte $AB,9", [8, 9]),
        ("LDA $C000\n AND #$F0\n TAX\n .byte $CB,$31\n BMI out", range(0xF, 0x80, 0x10)),
        ("LDA $C000\n AND $C001\n TAX\n CPX #$10\n BCS out", range(0x10)),
        ("LDA $C000\n CMP #$40\n BCS out\n ADC $C001\n TAX", range(0x100)),
        ("LDA $C000\n BIT $C001\n BEQ out\n TAX", range(1, 0x100)),
    ],
)
def test_each_operation_maps_its_values(body, want):
    """Each operation maps the bytes it takes, the carry and the bytes the code stored at a
    constant address included, and each branch keeps the values taking its edge."""
    src = f"play: {body}\nsite: LDA tab,X\nout: RTS\ndata:\ntab: .byte 0\nend:\n"
    assert values_at(src) == tuple(sorted(want))


@pytest.mark.parametrize(
    "body",
    [
        "LDA $C000\n TAX",
        "LDX #1\n .byte $BB,0,$C0",
        "LDX #1\n TSX",
        "LDA $C000\n ADC $C001\n TAX",
        "LDX #0\n PLA\n TAX",
        "LDX #4\n STX $10\n LDY #2\n STA $0E,Y\n LDX $10",
        "LDX #4\n STX $10\n STA ($20),Y\n LDX $10",
    ],
)
def test_what_the_code_does_not_bound_is_every_byte(body):
    """A load of a byte the code did not store, a stack pointer, an add of memory, a pull of
    what the routine did not push and a load of a byte an indexed or indirect store may have
    changed: any byte."""
    src = f"play: {body}\nsite: LDA tab,X\n RTS\ndata:\ntab: .byte 0\nend:\n"
    assert len(values_at(src)) == 256


CALLS = """
play:   LDX #3
        JSR keepx
        JSR setx
        LDY #0
        JSR keepx
site:   LDA tab,X
        RTS
keepx:  LDY #1
        RTS
setx:   LDX #9
        RTS
data:
tab:    .byte 0
end:
"""


def test_a_call_keeps_what_its_callee_may_not_write():
    """A call returns the callee's values of the registers its summary says it may write and
    the caller's of the others; a callee of no summary may write every one."""
    code, lb = code_of(CALLS)
    assert ranges.index_ranges(code)[lb["site"]].values == (3, 9)
    code.graph.maydef = {lb["keepx"]: {2}, lb["setx"]: {1}}
    assert ranges.index_ranges(code)[lb["site"]].values == (9,)


def test_code_no_modelled_path_reaches_knows_nothing():
    """An instruction no modelled edge reaches (past a computed transfer the code does not
    resolve) starts from no knowledge, and a call of no instruction returns any byte."""
    src = "play: LDX #1\n JMP ($C000)\nsite: LDA tab,X\n RTS\ndata:\ntab: .byte 0\nend:\n"
    assert len(values_at(src)) == 256
    src = "play: LDX #1\n JSR $E000\nsite: LDA tab,X\n RTS\ndata:\ntab: .byte 0\nend:\n"
    assert len(values_at(src)) == 256
    src = "play: LDX #1\n JSR $1000\nsite: LDA tab,X\n RTI\ndata:\ntab: .byte 0\nend:\n"
    src = src.replace(" JSR $1000", " .byte $20\nhi: .byte 0,$10")
    assert len(values_at(src, patched=("hi",))) == 256


def test_an_opcode_a_store_patches_takes_each_value_it_may_hold():
    """An instruction whose opcode a store patches is each form its cell's values give, and
    knows nothing where none are given."""
    src = "play: LDX #2\nop: INX\nsite: LDA tab,X\n RTS\ndata:\ntab: .byte 0\nend:\n"
    code, lb = code_of(src, patched=("op",))
    assert len(ranges.index_ranges(code)[lb["site"]].values) == 256
    img = T.assemble(src)[0]
    starts = sorted(code.forms)
    constant = set(range(0x10000)) - {lb["op"]}
    code = ranges.of_lift(img, starts, constant, {}, {lb["op"]: [0xE8, 0xCA]}, [], [lb["play"]])
    assert ranges.index_ranges(code)[lb["site"]].values == (1, 3)


def test_a_range_reports_its_hull_and_stride():
    """A range's JSON is its hull, count, stride and reasons."""
    r = ranges.Range((0, 7, 14), ("why",))
    assert r.json() == {"lo": 0, "hi": 14, "count": 3, "stride": 7, "why": ["why"]}
    assert r.bounded and ranges.Range((), ()).json()["lo"] is None


#: Two bytes play steps together, loaded apart: their difference, stored and read back the
#: next call, is always zero.
STORED = """
init:   RTS
play:   LDX diff
        LDA tab,X
        STA $C011
        LDA cnt
        SEC
        SBC cpy
        STA diff
        TAY
site:   LDA tab,Y
        STA $C010
        LDX cnt
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        STX cpy
        RTS
cnt:    .byte 0
cpy:    .byte 0
diff:   .byte 0
tab:    .byte 1,2,3,4,5,6,7,8
end:
"""


def test_a_stored_register_holds_what_the_runs_store_there():
    """A register a store copies holds only the bytes the runs give the bytes it writes: the
    difference of two loads the value flow takes apart is the one value its store's byte
    holds."""
    p, lb = lifted(STORED)
    assert p.extents.flowed[lb["site"]].values == (0,)


#: A routine loading a sequence entry by Y from one of two lists; a $FF entry is followed by
#: the position to go on from, which indexes the table.
SEQUENCE = """
init:   RTS
play:   LDY pos
        JSR get
        CMP #$FF
        BNE out
        INY
        JSR get
        TAY
site:   LDA tab,Y
        STA $C010
out:    LDX pos
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX pos
        RTS
get:    CPY #2
        BCS high
        LDA seq,Y
        RTS
high:   LDA seq2,Y
        RTS
pos:    .byte 0
seq:    .byte 9,8
seq2:   .byte 7,6,$FF,0,5
tab:    .byte 1,2,3,4,5,6,7,8,9,10
end:
"""


def test_a_callee_s_table_load_keeps_its_index_across_the_return():
    """A register a callee fills from one of its tables by an index it leaves keeps that index
    to the entries taking each branch after the return: past the $FF entry the next entry is
    the one position the lists hold there."""
    p, lb = lifted(SEQUENCE)
    assert p.extents.flowed[lb["site"]].values == (0,)


#: A byte whose high nibble selects, through a table of branch offsets play patches in, the
#: routine its low nibble goes to.
DISPATCH = """
init:   RTS
play:   LDX cnt
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX cnt
        LDA vals,X
        PHA
        LSR A
        LSR A
        LSR A
        LSR A
        TAY
        LDA offs,Y
        STA br+1
        PLA
        AND #$0F
        CLC
br:     .byte $90,$00
        RTS
        RTS
        RTS
        RTS
        TAY
site:   LDA tab,Y
        STA $C010
        RTS
cnt:    .byte 0
vals:   .byte $10,$21,$32
offs:   .byte 0,1,2,4
tab:    .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16
end:
"""


def test_a_patched_branch_keeps_the_values_related_to_its_offset():
    """Values derived from one byte (pushed, shifted, transferred, a table's entry stored as a
    branch offset, pulled, masked) stay related: the edge the patched offset takes keeps the
    byte to those selecting it, and with it its low nibble."""
    p, lb = lifted(DISPATCH)
    assert p.extents.flowed[lb["site"]].values == (2,)

"""How the C spells what a player's loops are made of: tests of a bit, counters, rows, positions
in programs, offsets from a pointer and the registers of a voice.

Each program here is a small player of its own, lifted with its run facts and replayed against
the reference interpreter.
"""

import operator
import re

import pytest
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_certified import proof, started
from deity_informant import cgen
from deity_informant.cgen.reader import Lift
from deity_informant.devices import Model, Named

pytestmark = T.pytestmark


def tune(prefix, tmp_path, src, calls=60, accs=(0,), **kw):
    """``(play's C, .h, info)`` of ``src``, lifted with the facts of what ``init`` leaves for each
    of ``accs`` and replayed from each."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, ("init", "play"), list(accs))
    facts = proof(img, labels, ("init", "play"), accs=list(accs))
    kw |= {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix}
    c, h, info = cgen.translate(img, ents, [T.W.IO], (), proof=facts, header="t.h", **kw)
    for a in accs:
        run = [("init", a)] + [("play", 0)] * calls
        T.play(tmp_path / str(a), c, info["headers"], img, labels, run)
    return c[c.index("CGEN_STORAGE") :], h, info


#: A pointer kept from call to call, stepped past each byte it gives, a counter at $01 beside it.
NEXT_BYTE = """
init:   LDA tabs
        STA $FB
        LDA tabs+1
        STA $FC
        LDA #$00
        STA $01
        RTS
play:   LDY #$01
        LDA ($FB),Y
        STA $C000
        INC $FB
        INC $01
        LDX $01
        CPX #$03
        BNE done
        LDA tabs
        STA $FB
        LDX #$00
        STX $01
done:   LDA $01
        STA $C001
        RTS
tabs:   .byte lo(p0),hi(p0)
        .byte 0,0,0,0
p0:     .byte 7,1,2,3,4
end:
"""


def test_a_displacement_of_a_pointer_is_a_number(prefix, tmp_path):
    """The byte after the one a pointer is at is at ``1 +`` it, whatever is kept at address 1."""
    c, h, _ = tune(prefix, tmp_path, NEXT_BYTE)
    assert re.search(r"R0_ORG 0x0001", h) and "data_at(O0_0, 1 + word_at(R1, 0))" in c


#: A program's byte tested by shifts, $40 a rest and $20 a tie, where another's sign lets it.
SHIFTED = """
init:   LDA #$00
        STA pos
        RTS
play:   LDX pos
        INX
        CPX #$05
        BNE keep
        LDX #$00
keep:   STX pos
        LDA stop,X
        BMI out
        LDA prog,X
        STA ctl
        ASL A
        BMI rest
        LDA ctl
        ASL A
        ASL A
        BMI tie
        LDA #$11
        STA $C000
        RTS
rest:   LDA #$10
        STA $C001
        RTS
tie:    LDA ctl
        STA $C002
out:    RTS
pos:    .byte 0
ctl:    .byte 0
prog:   .byte $01,$40,$20,$A0,$21
stop:   .byte 5,7,9,$80,0
end:
"""


def test_a_test_of_one_bit_masks_it(prefix, tmp_path):
    """Whichever shift and flag the code tests a bit by, the C masks that bit of the byte; the
    sign of a byte itself is its sign, compared with 0."""
    c, _, _ = tune(prefix, tmp_path, SHIFTED)
    assert re.search(r"\(v\d+ & 0x40\) [!=]= 0", c) and re.search(r"\(v\d+ & 0x20\) [!=]= 0", c)
    assert re.search(r"\(int8_t\)\w+\[v\d+\] (<|>=) 0\b", c)
    assert "<<" not in c


#: Three copies of a voice's code, each with the offset of its registers as a constant, and a
#: register at an offset the program stores.
VOICES = (
    """
init:   LDA #$00
        STA moved
        RTS
play:
"""
    + "".join(f"""
v{k}:     LDX #${7 * k:02X}
        INC freq{k}
        LDA freq{k}
        STA $C001,X
        AND #$05
        BEQ n{k}
        STA $C004,X
        INC gate{k}
n{k}:     JMP v{k + 1}
""" for k in range(3))
    + """
v3:     LDX moved
        STA $C001,X
        LDA freq0
        AND #$0F
        STA moved
        RTS
moved:  .byte 0
freq0:  .byte 3
gate0:  .byte 0
freq1:  .byte 5
gate1:  .byte 0
freq2:  .byte 9
gate2:  .byte 0
end:
"""
)


def voices(addr):
    """The register at ``addr`` of three voices of seven from $C000."""
    voice, reg = divmod(addr - 0xC000, 7)
    name = {1: "TONE_V_FREQ", 4: "TONE_V_CTRL"}.get(reg)
    return Named(name, voice, 0xC000 + reg, 7) if name and 0 <= voice < 3 else None


def test_a_voices_registers_print_by_name_where_the_code_reads_its_offset(prefix, tmp_path):
    """The offset each copy of a voice's code has names its registers; one the program stores may
    be any register's, and stays an address."""
    c, _, _ = tune(prefix, tmp_path, VOICES, devices=Model({}, names=voices))
    assert re.search(r"io_write\(TONE_V_CTRL\(0\) \+ v\d+, ", c)
    assert re.search(r"io_write\(TONE_V_FREQ\(0\) \+ v\d+, ", c)
    assert len(re.findall(r"io_write\(0xC0", c)) == 1


#: Instruments of 5 interleaved bytes, picked by a number the program counts: its offset, five
#: times the number, is kept for the calls that sound it.
ROWS = """
init:   LDA #$00
        STA num
        STA at
        STA wait
        RTS
play:   DEC wait
        BPL sound
        LDA #$02
        STA wait
        INC num
        LDA num
        AND #$03
        STA num
        ASL A
        ASL A
        CLC
        ADC num
        STA at
        TAY
        LDA rows+3,Y
        STA $C005
        LDA rows+4,Y
        STA $C006
sound:  LDY at
        LDA rows,Y
        STA $C002
        LDA rows+2,Y
        STA $C004
        RTS
num:    .byte 0
at:     .byte 0
wait:   .byte 0
rows:   .byte 1,2,3,4,5, 6,7,8,9,10, 11,12,13,14,15, 16,17,18,19,20
end:
"""


def test_interleaved_rows_are_read_by_their_fields(prefix, tmp_path):
    """Bytes read at one multiple of 5 are the fields of 5-byte rows, by the offset the code
    keeps, not by a number it would have to multiply."""
    c, h, info = tune(prefix, tmp_path, ROWS)
    assert {int(k, 16) for k in re.findall(r"\brow0\(\w+(?:\[0\])?\)->f(\w\w)", c)} == {0, 2, 3, 4}
    assert "struct row0 { uint8_t f00, f01, f02, f03, f04; };" in " ".join(h.split())
    [(name, row)] = info["rows"].items()
    assert name == "row0" and row["stride"] == 5 and "table" not in c
    assert "->" not in Lift(c, info).bytewise and f"{row['array']}[3 + (" in Lift(c, info).bytewise
    reads = [r for r in info["provenance"]["constructs"] if r["c"] == "row0"]
    assert len(reads) == c.count("row0(") and all(r["addrs"] for r in reads)


def test_a_row_only_the_data_spaces_keeps_its_arrays(prefix, tmp_path):
    """Where a row's byte gives the next one's offset, no code says how far apart rows lie."""
    src = ROWS.replace(
        """        ASL A
        ASL A
        CLC
        ADC num
""",
        """        LDY at
        LDA rows+1,Y
""",
    ).replace("1,2,3,4,5, 6,7,8,9,10, 11,12", "1,5,3,4,5, 6,10,8,9,10, 11,0")
    c, _, info = tune(prefix, tmp_path, src)
    assert "->" not in c and not info["rows"] and re.search(r"table\d\[1 \+ v\d+\]", c)


def test_arrays_a_layout_names_are_no_rows(prefix, tmp_path):
    """The caller's names say more than a row's number and offsets."""
    _, labels, _ = T.assemble(ROWS)
    layout = [(labels["rows"] + 2, 4, "wave", 5)]
    c, _, info = tune(prefix, tmp_path, ROWS, layout=layout)
    assert "->" not in c and "wave[" in c and not info["rows"]


#: A record found through a table of pointers, its bytes read at constants from the pointer.
RECORD = """
init:   LDA #$00
        STA num
        STA pos
        RTS
play:   INC num
        LDA num
        AND #$01
        TAX
        LDA lo,X
        STA $FB
        LDA hi,X
        STA $FC
        LDY #$00
        LDA ($FB),Y
        STA $C005
        LDY #$03
        LDA ($FB),Y
        STA $C006
        {}
        LDA ($FB),Y
        STA $C004
        RTS
num:    .byte 0
pos:    .byte 0
lo:     .byte lo(r0),lo(r1)
hi:     .byte hi(r0),hi(r1)
r0:     .byte 1,2,3,4,5,6,7
r1:     .byte 7,8,9,10,11,12,13
end:
"""


@pytest.mark.parametrize(
    "last,row", [("LDY #$05", True), ("LDY num", False)], ids=["row", "program"]
)
def test_bytes_at_constants_from_a_pointer_are_fields(prefix, tmp_path, last, row):
    """A pointer read at several constants is at a row; one read at a position the program
    keeps too is at a program, whose bytes are found from the pointer."""
    src = RECORD.format(last)
    if not row:
        src = src.replace("        LDY num", "        LDA num\n        AND #$03\n        TAY")
    c, h, _ = tune(prefix, tmp_path, src)
    fields = re.findall(r"row_at\(O0_0, v\d+\)->f(\w\w)", c)
    assert fields == (["00", "03", "05"] if row else []) and ("struct O0_0_row" in h) == row
    assert row or re.search(r"data_at\(O0_0, 3 \+ v\d+\)", c)


#: Three voices' counters: one ends below zero and one at zero, a number is added to a byte the
#: chip gets, and a position is read before it is stepped.
COUNTERS = """
init:   LDA #$00
        STA pos
        RTS
play:   LDX #$02
voice:  DEC len,X
        BPL held
        LDA #$02
        STA len,X
held:   DEC gate,X
        BNE on
        LDA #$05
        STA gate,X
        STA $C000,X
on:     LDA sum,X
        CLC
        ADC rate,X
        STA sum,X
        STA $C003,X
        DEX
        BPL voice
        LDY pos
        TYA
        INC pos
        STA $C007
        RTS
pos:    .byte 0
len:    .byte 0,1,2
gate:   .byte 3,4,5
sum:    .byte 0,0,0
rate:   .byte 1,2,3
end:
"""


def test_a_byte_stepped_in_place_is_one_update(prefix, tmp_path):
    """A counter is stepped where it is tested, for the number the program tests it for after
    the step, and what is added to a byte is added to it; a byte read before its step keeps
    its variable, and the step of a variable is an assignment."""
    c, _, info = tune(prefix, tmp_path, COUNTERS)
    assert re.search(r"if \(\(int8_t\)--(\w+)\[v\d+\] < 0\) \{\s*\1\[v\d+\] = 2;", c)
    assert re.search(r"if \(--(\w+)\[v\d+\] == 0\) \{\s*\1\[v\d+\] = 5;", c)
    assert re.search(r"uint8_t (v\d+) = \w+\[v\d+\] \+= \w+\[v\d+\];\s*io_write\([^;]*, \1\);", c)
    assert re.search(r"(v\d+) = (\S+);\s*\2 = \1 \+ 1;", c) and not re.search(r"--v|\+\+v", c)
    _, labels, _ = T.assemble(COUNTERS)
    steps = [x for x in info["provenance"]["constructs"] if labels["gate"] in x["addrs"]]
    assert {x["construct"] for x in steps} == {"table-read", "table-write"}


#: A loop that steps a byte in memory and ends on a test: of the byte before the step (``LDA``
#: comes first) or after it (``LDA`` comes last).
PASSES = """
init:   LDA #$03
        STA left
        RTS
play:   LDA #$05
        STA $C002
loop:   {}
        PHA
        INC seen
        LDA seen
        STA $C000
        PLA
        CMP #{}
        {} loop
        LDA #{}
        STA left
        RTS
left:   .byte 3
seen:   .byte 0
end:
"""


@pytest.mark.parametrize("old", [True, False], ids=["before", "after"])
@pytest.mark.parametrize(
    "step, number, again, first",
    [
        pytest.param("DEC", 1, "BNE", 3, id="down to a number"),
        pytest.param("DEC", 2, "BCS", 4, id="down past a bound"),
        pytest.param("INC", 6, "BNE", 2, id="up to a number"),
        pytest.param("INC", 5, "BCC", 1, id="up past a bound"),
    ],
)
def test_a_loops_test_reads_the_byte_it_tests(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    prefix, tmp_path, step, number, again, first, old
):
    """A loop ends on the byte from before its step or from after it, as the program tests: the
    variable tested holds the one its number is for, of all the byte's values."""
    ways = ["LDA left", f"{step} left"]
    body = "\n        ".join(ways if old else ways[::-1])
    src = PASSES.format(body, f"${number:02X}", again, f"${first:02X}")
    c, _, _ = tune(prefix, tmp_path, src, calls=8)
    by = 1 if step == "INC" else -1
    held = re.search(r"uint8_t (v\d+) = R0\[0\];\s*R0\[0\] = \1 [+-] 1;", c)
    update = re.search(r"uint8_t (v\d+) = (?:--|\+\+)R0\[0\];", c)
    assert bool(held) != bool(update), c
    [(op, k)] = re.findall(rf"if \({(held or update)[1]} (==|<=|>) (\w+)\)", c)
    end = {"BNE": operator.eq, "BCS": operator.lt, "BCC": operator.ge}[again]
    shown = {"==": operator.eq, "<=": operator.le, ">": operator.gt}[op]
    for was in range(256):
        now = was + by & 0xFF
        assert shown(was if held else now, int(k, 0)) == end(was if old else now, number), c

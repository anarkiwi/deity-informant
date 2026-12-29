"""How the C spells what a player's loops are made of: tests of a bit, counters, rows, positions
in programs, offsets from a pointer and the registers of a voice.

Each program here is a small player of its own, lifted with its run facts and replayed against
the reference interpreter.
"""

import operator
import re
from types import SimpleNamespace

import numpy as np
import pytest
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_certified import proof, started
from deity_informant import cgen
from deity_informant.cgen import printer
from deity_informant.cgen.reader import Lift
from deity_informant.cgen.rows import Bytes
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
    c, h, _ = tune(prefix, tmp_path, NEXT_BYTE, storage="shared")
    assert re.search(r"R0_ORG 0x0001", h) and "sequence_at(O0_0, word_at(cursor_span0, 0), 1)" in c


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
    assert re.search(r"io_write\(TONE_V_CTRL\(v\d+\), ", c)
    assert re.search(r"io_write\(TONE_V_FREQ\(v\d+\), ", c)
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


def interleaved(strides, reads, songs):
    """A player of tables of interleaved rows, one after another, of ``strides`` bytes. Each
    call reads the bytes ``reads`` (``[(table, field)]``) of a row whose bit ``songs`` sets for
    the song, ``[(bits, first row, rows)]``, so a song leaves bytes, fields and rows unread, and
    through a pointer the byte before the tables or the one after."""
    bits, firsts, counts = zip(*songs)
    out = [
        "init:   TAX\n LDA bits,X\n STA mask\n LDA firsts,X\n STA first\n STA num",
        " CLC\n ADC counts,X\n STA last\n RTS",
        "play:   INC num\n LDA num\n CMP last\n BCC go\n LDA first",
        "go:     STA num\n AND #$01\n TAX\n LDA lo,X\n STA $FB\n LDA hi,X\n STA $FC",
        " LDY #$00\n LDA ($FB),Y\n STA $C0FF",
    ]
    for i, (table, field) in enumerate(reads):
        if not i or strides[table] != strides[reads[i - 1][0]]:
            out += [" LDA num", *[" ASL A"] * (strides[table].bit_length() - 1), " TAY"]
        if not all(b >> i & 1 for b in bits):
            out += [f" LDA mask\n AND #${1 << i:02X}\n BEQ n{i}"]
        out += [f" LDA t{table}+{field},Y\n EOR #${i:02X}\n STA $C0{i * i:02X}\nn{i}:"]
    out += [" RTS", *(f"{x}: .byte 0" for x in ("num", "mask", "first", "last"))]
    out += ["lo: .byte lo(before),lo(after)", "hi: .byte hi(before),hi(after)"]
    data = {"bits": bits, "firsts": firsts, "counts": counts, "before": [0x5A]}
    rows = max(a + n for _, a, n in songs)
    for t, stride in enumerate(strides):
        data[f"t{t}"] = [(37 * (i + 1) + 101 * t) % 256 for i in range(rows * stride + 2)]
    out += [f"{x}:\n" + "\n".join(f" .byte {b}" for b in bs) for x, bs in data.items()]
    return "\n".join([*out, "after: .byte $A5", "end:", ""])


@pytest.mark.parametrize(
    "strides,reads,songs",
    [
        ([8], [(0, 0), (0, 6)], [(0b11, 0, 4), (0b10, 0, 4), (0b10, 2, 3)]),
        ([2, 2], [(0, 0), (0, 1), (1, 1), (1, 0)], [(15, 0, 5), (0b1100, 1, 2)]),
        ([8, 8], [(0, 5), (0, 7), (1, 0), (1, 7)], [(15, 0, 3), (0b1001, 1, 2), (0b0110, 2, 1)]),
        ([2], [(0, 0), (0, 1), (0, 3), (0, 2)], [(15, 0, 4), (15, 2, 1)]),
        ([4, 8], [(0, 1), (0, 2), (1, 0), (1, 5), (1, 6)], [(31, 3, 4), (0b01001, 0, 2)]),
        ([16], [(0, 0), (0, 9), (0, 15)], [(7, 0, 3), (0b100, 1, 1), (0b010, 0, 3)]),
    ],
    ids=["first field", "adjacent", "two", "overlapping", "strides", "wide"],
)
def test_rows_keep_their_bytes_apart_where_a_song_reads_some(
    prefix, tmp_path, strides, reads, songs
):
    """The header of a song keeps only the bytes it reads, but a row's fields stay as far apart
    as the program has them, whichever fields and rows the song leaves unread. Bytes a row's
    length and more past its first are fields of another row, in the same array."""
    src = interleaved(strides, reads, songs)
    c, h, info = tune(prefix, tmp_path, src, calls=20, accs=range(len(songs)))
    want = [strides[t] for t, _ in sorted({(t, field // strides[t]) for t, field in reads})]
    assert [row["stride"] for row in info["rows"].values()] == want and "#define B0_ORG" in h
    assert len(re.findall(r"\brow\d\(\w+\)->f\w\w\b", c)) == len(reads)
    for row in info["rows"].values():
        assert f"#define {row['array']} " in h


@pytest.mark.parametrize("seed", range(8))
def test_generated_rows_play_as_the_program_does(prefix, tmp_path, seed):
    """Tables of any lengths of row, songs that leave any of their fields and rows unread."""
    rng = np.random.default_rng(seed)
    strides = [int(k) for k in rng.choice([2, 4, 8, 16], size=rng.integers(1, 4))]
    fields = [(t, int(f)) for t, k in enumerate(strides) for f in rng.permutation(k)[:3]][:8]
    full = (1 << len(fields)) - 1
    songs = [(full, 0, 4)]
    songs += [(int(rng.integers(1, full)), int(rng.integers(4)), 1 + s) for s in range(3)]
    src = interleaved(strides, fields, songs)
    _, _, info = tune(prefix, tmp_path, src, calls=12, accs=range(len(songs)))
    assert {row["stride"] for row in info["rows"].values()} <= set(strides)


@pytest.mark.parametrize("base,one", [(0x1000, True), (0x1008, True), (0x0FFF, False)])
@pytest.mark.parametrize("arrays", [{"table0": 0x1000}, {"table0": 0x1000, "table1": 0x1022}])
def test_a_row_has_one_array_that_holds_it(base, one, arrays):
    """Rows are those of one array of the C, their first byte in it: of a region, or of a block
    where the C reads both regions from it."""
    blocks = {"apart": set(), "joined": {0}}
    for name, used in blocks.items():
        mem = SimpleNamespace(regions=[(0x1000, 0x20), (0x1022, 0x10)])
        mem.block_of, mem.moves = lambda lo, hi: 0, lambda a: a >= 0x1000
        mod = SimpleNamespace(mem=mem, uses=SimpleNamespace(blocks=used))
        mod.dobjs = {a: (x, k, set()) for k, (x, a) in enumerate(arrays.items())}
        got = printer.Module.holding(mod, base, arrays)
        assert got == (0 if one and (name == "joined" or len(arrays) == 1) else None)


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
    assert row or re.search(r"sequence_at\(O0_0, v\d+, 3\)", c)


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
    held = re.search(r"uint8_t (v\d+) = latch_cell0;\s*latch_cell0 = \1 [+-] 1;", c)
    update = re.search(r"uint8_t (v\d+) = (?:--|\+\+)latch_cell0;", c)
    assert bool(held) != bool(update), c
    [(op, k)] = re.findall(rf"if \({(held or update)[1]} (==|<=|>) (\w+)\)", c)
    end = {"BNE": operator.eq, "BCS": operator.lt, "BCC": operator.ge}[again]
    shown = {"==": operator.eq, "<=": operator.le, ">": operator.gt}[op]
    for was in range(256):
        now = was + by & 0xFF
        assert shown(was if held else now, int(k, 0)) == end(was if old else now, number), c


class _Func:
    """A function of the bytes ``made``: ``{byte: (byte it is made of or None, how)}``."""

    def __init__(self, name, made, defs=None):
        self.name, self.made, self.defs = name, made, defs or {}
        self.types = dict.fromkeys([*made, *(u for u, _ in made.values() if u)], "i8")

    def walk(self):
        """Its operations."""
        return self.defs.values()

    def free_values(self, v, _):
        """The bytes ``v`` is made of."""
        u = self.made.get(v, (v, None))[0]
        return {u} if u else set()

    def values(self, v, given):
        """What ``v`` is for each value given."""
        u, how = self.made.get(v, (v, lambda x: x))
        return how(given[u]) if u else how(None)


def _bytes(sources, *funcs):
    """The :class:`Bytes` of ``funcs``, the arguments ``sources`` names passed values."""
    records = SimpleNamespace(sources=lambda f, u: sources.get((f.name, u), []))
    return Bytes(SimpleNamespace(funcs=funcs, records=records))


def test_a_byte_takes_what_every_way_round_a_loop_gives_it():
    """Two arguments each passed on as the other: every value either is given reaches both."""
    f = _Func(
        "f",
        {
            "three": (None, lambda _: np.array([3])),
            "up": ("b", lambda x: x + 2 & 15),
            "same": ("a", lambda x: x),
            "low": ("a", lambda x: x & 1),
        },
    )
    calls = {"a": ("three", "up"), "b": ("same",)}
    passed = {
        ("f", k): [(f, SimpleNamespace(args=[x]), 0, None) for x in v] for k, v in calls.items()
    }
    held = _bytes(passed, f)
    assert np.flatnonzero(held.of(f, "low")).tolist() == [1]
    assert np.flatnonzero(held.of(f, "up")).tolist() == list(range(1, 16, 2))
    assert held.of(f, "c").all()

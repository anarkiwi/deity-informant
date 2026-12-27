"""The constants a layout names: only the numbers proven to be its values, and nothing but their
spelling (docs/cgen.md, *Named values*)."""

# pylint: disable=protected-access,unbalanced-tuple-unpacking

import json
import re

import pytest

import test_cgen as T
from test_certified import plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen
from deity_informant.cgen import cnodes as cn, printer, reader, statements
from deity_informant.cgen.layout import Enum, Layout, Table

pytestmark = T.pytestmark

FX = Enum("fx", {1: "FX_UP", 2: "FX_DOWN", 3: "FX_GLIDE", 4: "FX_VOLUME"})
NIBBLE = Enum("nibble_fx", {2: "SET_ATTACK", 3: "SET_DECAY", 4: "SET_WAVE", 5: "SET_SUSTAIN"})

#: Two voices take their effect from the song: one below $20 jumps through a table of words from
#: effect 1, one from there by its high nibble through a table of branch offsets from 2.
SONG = """
init:   LDX #0
        STX step
        RTS
play:   LDX step
        LDA song,X
        STA fx
        LDA song+1,X
        STA fx+1
        INX
        INX
        CPX #end-song
        BNE keep
        LDX #0
keep:   STX step
        LDX #1
voice:  JSR run
        DEX
        BPL voice
        RTS
run:    LDA fx,X
        BEQ none
        CMP #$20
        BCS small
        ASL A
        TAY
        LDA big-2,Y
        STA jump+1
        LDA big-1,Y
        STA jump+2
        LDA pitch,X
jump:   JMP none
none:   RTS
up:     CLC
        ADC #3
        JMP put
down:   SEC
        SBC #3
put:    STA pitch,X
        STA $C000,X
        RTS
glide:  STA $C002,X
        RTS
volume: STA $C004,X
        LDA #3
        STA $C006
        STA fx,X
        RTS
small:  PHA
        LSR A
        LSR A
        LSR A
        LSR A
        TAY
        LDA offs-2,Y
        STA br+1
        PLA
        AND #15
        CLC
br:     BCC s2
s2:     STA $C008,X
        RTS
s3:     STA $C00A,X
        RTS
s4:     STA $C00C,X
        RTS
s5:     STA $C00E,X
        RTS
fx:     .byte 0,0
step:   .byte 0
pitch:  .byte 40,50
big:    .byte lo(up),hi(up),lo(down),hi(down),lo(glide),hi(glide),lo(volume),hi(volume)
offs:   .byte 0,s3-s2,s4-s2,s5-s2
song:   .byte {0}
end:
"""
PLAYED = SONG.format("1,2,3,4,$25,$31,$42,$53,0,1,2,$20")


def dispatches(lb):
    """The layout of :data:`SONG`: what each table is indexed by."""
    return [
        Table(lb["big"], 4, "big_fx_lo", stride=2, before=2, index=FX),
        Table(lb["big"] + 1, 4, "big_fx_hi", stride=2, before=2, index=FX),
        Table(lb["offs"], 4, "small_fx", before=2, index=NIBBLE),
        Table(lb["fx"], 2, "voice_fx"),
    ]


def held(lb):
    """The layout of :data:`SONG`: what its effect cells hold."""
    return [Table(lb["fx"], 2, "voice_fx", values=FX)]


def laid(made, **kw):
    """The ``translate`` options of the layout ``made`` gives of the labels."""
    return lambda lb: {**kw, "layout": made(lb)}


def bare(made):
    """:func:`laid` of ``made`` with no named value."""
    return laid(lambda lb: [Table(*(getattr(t, k) for k in FIELDS)) for t in made(lb)])


FIELDS = ("address", "length", "name", "stride", "before", "points")


def spelled(c, enums):
    """C text ``c`` with each of ``enums``' names as its number, and no spaces."""
    values = {x: k for named in enums.values() for x, k in named.items()}
    names = re.compile(r"\b(?:" + "|".join(values) + r")\b")
    got = names.sub(lambda m: str(values[m[0]]), c)
    return re.sub(r"\s+", "", re.sub(r"\b0x[0-9A-F]+\b", lambda m: str(int(m[0], 0)), got))


@pytest.mark.parametrize("opts", [{}, {"compact": True}, {"placed": True}])
def test_a_dispatchs_index_names_its_cases(prefix, tmp_path, opts):
    """A word table from effect 1 and branch offsets by the high nibble: each switch has its
    table's names, the C is the same with their numbers, and it replays."""

    def with_opts(made):
        return lambda lb: {**made(lb), **opts}

    labels, img, (c, _, _), (c1, h1, info) = translated(
        prefix, PLAYED, with_opts(bare(dispatches)), with_opts(laid(dispatches))
    )
    assert re.search(r"switch \(v\d+\) \{\s+case FX_UP:", c1) and "enum fx {" in h1
    assert re.search(r"switch \(v\d+ >> 4\) \{\s+case SET_ATTACK:", c1)
    assert set(re.findall(r"case (\w+):", c1)) == {x for e in info["enums"].values() for x in e}
    assert spelled(c1, info["enums"]) == spelled(c, info["enums"])
    plays(tmp_path, img, labels, c1, info, 12)


def test_a_cells_values_name_what_is_tested_and_stored(prefix, tmp_path):
    """The cell's byte names the effects it is compared with and the one stored in it, not a
    number written elsewhere nor the high nibble's."""
    labels, img, (c, _, _), (c1, _, info) = translated(prefix, PLAYED, bare(held), laid(held))
    assert spelled(c1, info["enums"]) == spelled(c, info["enums"])
    assert re.search(r"voice_fx\[v\d+\] = FX_GLIDE;", c1) and re.search(r"0xC006, 3\)", c1)
    assert re.search(r"switch \(v\d+ >> 4\) \{\s+case 2:", c1) and "case FX_UP:" in c1
    plays(tmp_path, img, labels, c1, info, 12)


def test_two_songs_of_one_player_keep_one_c(prefix):
    """Other effects in another order: the same names and ``.c``."""
    songs = PLAYED, SONG.format("$53,$42,4,3,2,1,$31,$25,$20,0,2,1")
    a, b = (translated(prefix, src, laid(dispatches))[2] for src in songs)
    assert a[0] == b[0] and a[2]["enums"] == b[2]["enums"] and a[1] != b[1]


def test_the_reader_and_the_report_say_what_a_constant_is(prefix):
    _, _, (c, _, info) = translated(prefix, PLAYED, laid(dispatches))
    lift = reader.Lift(c, json.loads(json.dumps(cgen.info_json(info))))
    for x, (enum, value) in lift.constants.items():
        assert lift.kind(x) == "constant" and info["enums"][enum][x] == value
    rows = {r["name"]: r for r in info["layout"]}
    assert rows["big_fx_lo"]["index"]["enum"] == "fx" and "values" not in rows["big_fx_lo"]
    for row in (rows["big_fx_lo"]["index"], rows["small_fx"]["index"]):
        assert row["used"] and not set(row["used"]) & set(row["unused"])


#: A byte either of two cells gives is tested; one is the note, one the effect, which is tested
#: alone too. Then the song gives the next of each.
MIXED = """
init:   LDX #0
        STX step
        RTS
play:   LDA note
        JSR test
        LDA cmd
        JSR test
        LDA cmd
        CMP #2
        BNE next
        STA $C002
next:   LDX step
        LDA notes,X
        STA note
        LDA cmds,X
        STA cmd
        INX
        TXA
        AND #3
        STA step
        RTS
test:   CMP #3
        BNE no
        LDA #3
        STA $C000
        RTS
no:     STA $C001
        RTS
step:   .byte 0
note:   .byte 0
cmd:    .byte 0
notes:  .byte 3,1,2,3
cmds:   .byte 1,2,3,4
end:
"""
NOTE = Enum("note", {3: "NOTE_D"})


@pytest.mark.parametrize("other", [NOTE, None])
def test_sources_that_disagree_leave_the_number(prefix, tmp_path, other):
    """A test of a byte that is an effect from one caller and from the other a note, or nothing
    the layout names, stays a number; the effect's own test has its name."""

    def mixed(lb):
        return [Table(lb["cmd"], 1, "cmd", values=FX), Table(lb["note"], 1, "pitch", values=other)]

    labels, img, (c, _, _), (c1, _, info) = translated(prefix, MIXED, bare(mixed), laid(mixed))
    assert spelled(c1, info["enums"]) == spelled(c, info["enums"])
    assert info["enums"] == {"fx": {"FX_DOWN": 2}} and "== FX_DOWN)" in c1
    assert "every path" in info["layout"][0]["values"]["unused"]["FX_GLIDE"]
    plays(tmp_path, img, labels, c1, info, 8)


#: Two copies of one routine, each called twice, test the note and the effect.
COPIES = """
init:   RTS
play:   LDA note
        JSR one
        LDA note
        JSR one
        LDA cmd
        JSR two
        LDA cmd
        JSR two
        INC note
        INC cmd
        RTS
one:    CMP #3
        BNE no1
        STA $C000
        RTS
no1:    STA $C001
        RTS
two:    CMP #3
        BNE no2
        STA $C000
        RTS
no2:    STA $C001
        RTS
note:   .byte 0
cmd:    .byte 1
end:
"""


@pytest.mark.parametrize("cell", ["note", "cmd"])
def test_code_joined_from_two_routines_has_the_names_of_both_or_none(prefix, tmp_path, cell):
    """The routines print as one function, so its test is of either's byte."""

    def one(lb):
        return [Table(lb[cell], 1, "effect", values=FX)]

    labels, img, (c, _, info) = translated(prefix, COPIES, laid(one))
    assert info["structure"]["folded"] == 1 and "FX_GLIDE" not in c and not info["enums"]
    plays(tmp_path, img, labels, c, info, 5)


#: The effect is tested for 3 before it indexes a table from 1, and for 2 after.
INDEXED = """
init:   RTS
play:   LDA cmd
        CMP #3
        BEQ wrap
        TAY
        LDA gain-1,Y
        STA $C000
        CPY #2
        BNE step
        STA $C001
step:   INC cmd
        RTS
wrap:   LDA #1
        STA cmd
        STA $C002
        RTS
cmd:    .byte 1
gain:   .byte 9,8,7,6
end:
"""


#: The effect's half indexes the table: 4, tested after, is the table's number 2.
HALVED = """
init:   RTS
play:   LDX cmd
        TXA
        LSR A
        TAY
        LDA gain-1,Y
        STA $C000
        CPX #4
        BNE step
        STA $C001
step:   INX
        TXA
        AND #7
        ORA #2
        STA cmd
        RTS
cmd:    .byte 2
gain:   .byte 9,8,7
end:
"""


def test_a_number_that_is_not_the_index_keeps_its_own(prefix):
    def gains(lb):
        return [Table(lb["gain"], 3, "gain", before=1, index=FX)]

    _, _, (c, _, info) = translated(prefix, HALVED, laid(gains))
    assert not info["enums"] and re.search(r"[!=]= 4\b", c)


#: Three voices of a counter and an effect each, both tested for 3.
VOICES = """
init:   RTS
play:   LDX #4
voice:  DEC wait,X
        LDA wait,X
        CMP #3
        BNE test
        LDA #9
        STA $C000,X
test:   LDA fx,X
        CMP #3
        BNE next
        LDA #1
        STA $C008,X
next:   INC fx,X
        DEX
        DEX
        BPL voice
        RTS
fx:     .byte 0
wait:   .byte 5,1,5,2,6
end:
"""


@pytest.mark.parametrize(
    "src, cell, table, enum, number, kept",
    [
        pytest.param(
            INDEXED, "gain", (4, "gain", 1, 1), "index", {"FX_DOWN": 2}, 3, id="indexed the table"
        ),
        pytest.param(
            VOICES, "fx", (3, "voice_fx", 2), "values", {"FX_GLIDE": 3}, 4, id="a voice's effect"
        ),
    ],
)
def test_another_test_of_the_same_number_keeps_it(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    prefix, tmp_path, src, cell, table, enum, number, kept
):
    """Only a number tested after it indexed the table is its index, and of two fields of the
    voices tested for one number only the effect's has its name (the counter is tested before
    its step, for 4)."""

    def given(lb):
        return [Table(lb[cell], *table, **{enum: FX})]

    labels, img, (c, _, _), (c1, _, info) = translated(prefix, src, bare(given), laid(given))
    [name] = number
    assert spelled(c1, info["enums"]) == spelled(c, info["enums"])
    assert info["enums"] == {"fx": number} and c1.count(name) == 1
    assert re.search(rf"[!=]= {kept}\b", c1), c1
    plays(tmp_path, img, labels, c1, info, 8)


#: Three voices' effects, two bytes apart, call through a table; the first call clears them byte
#: by byte.
CLEARED = """
init:   LDA #1
        STA fresh
        RTS
play:   LDA fresh
        BEQ go
        LDA #0
        STA fresh
        LDX #4
clear:  STA fx,X
        DEX
        BPL clear
go:     LDX #4
voice:  LDY fx,X
        LDA jumps,Y
        STA call+1
        LDA jumps+4,Y
        STA call+2
        LDA gain,X
call:   JSR hold
        DEX
        DEX
        BPL voice
        RTS
hold:   STA $C000,X
        INC fx,X
        RTS
up:     STA $C001,X
        INC fx,X
        RTS
down:   STA $C008,X
        INC fx,X
        RTS
glide:  STA $C009,X
        LDA #0
        STA fx,X
        RTS
fresh:  .byte 0
fx:     .byte 0
gain:   .byte 5,1,5,2,6
jumps:  .byte lo(hold),lo(up),lo(down),lo(glide),hi(hold),hi(up),hi(down),hi(glide)
end:
"""


@pytest.mark.parametrize("opts", [{}, {"proof": False}])
def test_a_voices_byte_of_an_array_is_found_with_and_without_runs(prefix, tmp_path, opts):
    """The index's steps, or the runs, tell the effects from the bytes between them."""
    fx = Enum("fx", {0: "FX_HOLD", 1: "FX_UP", 2: "FX_DOWN", 3: "FX_GLIDE"})

    def cells(lb):
        return [Table(lb["fx"], 3, "voice_fx", 2, values=fx)]

    labels, img, (c, _, _), (c1, _, info) = translated(
        prefix, CLEARED, lambda lb: {**bare(cells)(lb), **opts}, laid(cells, **opts)
    )
    assert spelled(c1, info["enums"]) == spelled(c, info["enums"])
    assert info["enums"]["fx"] == {x: k for k, x in fx.values.items()}
    assert re.search(r"\w+\[v\d+\] = 0;", c1) and "= FX_HOLD;" in c1
    plays(tmp_path, img, labels, c1, info, 8)


def test_an_access_the_runs_place_elsewhere_names_nothing(prefix, monkeypatch):
    """An instruction whose runs' addresses are none this access takes is of no table."""
    monkeypatch.setattr(printer.Module, "own_accesses", lambda *_: {0})
    _, _, (_, _, info) = translated(prefix, PLAYED, laid(held))
    assert not info["enums"]


def constant(value):
    """``v5 == 3`` whose constant is the named value ``value``."""
    test = cn.binop("==", cn.ident("v5"), cn.const(3))
    cn.prov(test.right).called = value
    return test


def test_equal_statements_joined_keep_what_they_agree_on():
    """A jump or tail printed once for several, and one of the equal tests a rewrite may keep."""
    fx, note = (FX, 3), (NOTE, 3)
    for other, left in ((fx, fx), (note, None), (None, None)):
        _, [jump] = statements.shared_jump([[cn.ret(constant(fx))], [cn.ret(constant(other))]])
        assert cn.called(jump.expr.right) == left
        tail = [cn.assign("v6", constant(fx)), cn.ret()]
        then = [cn.assign("v6", constant(other)), cn.ret()]
        kept = statements.merge_tails(
            [cn.when(cn.ident("v7"), [cn.assign("v8", cn.const(1)), *then]), *tail]
        )
        assert len(kept[0].iftrue.block_items) == 1 and cn.called(tail[0].rvalue.right) == left
        body = [cn.when(constant(fx), []), cn.when(constant(other), [])]
        cn.settle(body)
        assert [cn.called(x.cond.right) for x in body] == [left, left]


def test_the_cs_own_name_is_not_taken(prefix):
    """An enumerator the C has as another name keeps its number and says why."""

    def clash(lb):
        return [Table(lb["fx"], 2, "voice_fx", values=Enum("fx", {3: "play", 1: "FX_UP"}))]

    _, _, (c, _, info) = translated(prefix, PLAYED, laid(clash))
    [row] = info["layout"]
    assert row["values"]["unused"]["play"] == "the C has the name" and "void play(" in c


@pytest.mark.parametrize(
    "tables, why",
    [
        ([Table(0, 1, "a", values=Enum("fx", {1: "2ND"}))], "no C identifier"),
        ([Table(0, 1, "a", values=Enum("fx", {1: "while"}))], "reserved"),
        ([Table(0, 1, "a", values=Enum("fx", {1: "R0_LEN"}))], "reserved"),
        ([Table(0, 1, "a", values=Enum("fx", {1: "INT8_MAX"}))], "reserved"),
        ([Table(0, 1, "a", values=Enum("int", {1: "UP"}))], "reserved"),
        ([Table(0, 1, "a", values=Enum("fx", {1: "a"}))], "one enumerator's name"),
        ([Table(0, 1, "a", values=Enum("fx", {1: "UP", 2: "UP"}))], "one enumerator's name"),
        ([Table(0, 1, "a", values=Enum("fx", {256: "UP"}))], "no byte"),
        ([Table(0, 1, "a", values=FX, index=Enum("fx", {1: "UP"}))], "one name"),
    ],
)
def test_a_malformed_enumeration_is_refused(tables, why):
    with pytest.raises(ValueError, match=why):
        Layout(tables)


def test_tables_may_share_an_enumeration():
    """The same names given twice are one enumeration."""
    again = Enum("fx", dict(FX.values))
    assert len(Layout([Table(0, 1, "a", values=FX), Table(1, 1, "b", index=again)]).tables) == 2

"""The names a caller's layout gives the program's data: which take them, which keep theirs, and
that nothing but names changes (docs/cgen.md, *Layout names*)."""

# pylint: disable=unbalanced-tuple-unpacking

import json
import re

import pytest

import test_cgen as T
from test_certified import plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_extents import STORES, short_dst
from deity_informant import cgen
from deity_informant.cgen import reader
from deity_informant.cgen.layout import Layout, Table

pytestmark = T.pytestmark

#: A song position picks a pattern through a pointer table kept as two byte arrays; its note,
#: from 1, indexes a table from one below it; three voices' levels, two bytes apart, fall.
SONG = """
init:   LDX #0
        STX step
        STX $FB
        RTS
play:   LDX step
        LDA plo,X
        STA $FB
        LDA phi,X
        STA $FC
        LDY #0
        LDA ($FB),Y
        TAY
        LDA freq-1,Y
        STA $C000
        LDA wave+2,X
        STA $C001
        LDA wave,X
        STA $C002
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX step
        LDA before
        STA $C004
        LDX #4
fall:   DEC level,X
        LDA level,X
        STA $C003
        DEX
        DEX
        BPL fall
        RTS
step:   .byte 0
gap:    .byte 9
level:  .byte 30,0,40,0,50
plo:    .byte lo(p0),lo(p1),lo(p2)
phi:    .byte hi(p0),hi(p1),hi(p2)
wave:   .byte 65,17,33,129,64
before: .byte 7
freq:   .byte 20,21,22,23
p0:     .byte {0}
p1:     .byte {1}
p2:     .byte {2}
end:
"""
NOTES = SONG.format(1, 2, 4)


def tables(lb):
    """The layout of :data:`SONG`."""
    return [
        Table(lb["step"], 1, "song_step"),
        Table(lb["level"], 3, "voice_level", stride=2),
        Table(lb["plo"], 3, "pattern_ptr_lo", points="pattern"),
        Table(lb["phi"], 3, "pattern_ptr_hi", points="pattern"),
        Table(lb["wave"], 5, "waveforms"),
        Table(lb["freq"], 4, "pitch", before=1),
    ]


def laid(made, **kw):
    """The ``translate`` options of the layout ``made`` gives of the labels."""
    return lambda lb: {**kw, "layout": made(lb)}


def renamed(a, b):
    """``{old: new}`` of the words C texts ``a`` and ``b`` differ in; each stands for one, but
    a word's stem, which an array may have too, is told from it."""
    stem = re.compile(r"\b(word(?:_set)?\(\s*)(?=\w)")
    left, right = (re.findall(r"\w+|[^\w\s\\]", stem.sub(r"\1stem_", x)) for x in (a, b))
    assert len(left) == len(right)
    pairs = {(x, y) for x, y in zip(left, right) if x != y}
    to = dict(pairs)
    assert len(to) == len(pairs) == len(set(to.values())) and not set(to.values()) & set(left)
    return to


def test_a_layout_changes_only_names(prefix, tmp_path):
    """The ``.c`` and every state's header are those without a layout once the names are put
    back; both states replay, and the reader knows each name for what it was."""
    labels, img, (c, _, info), (c1, h1, info1) = translated(prefix, NOTES, {}, laid(tables))
    old, new = lifts = [
        reader.Lift(x, json.loads(json.dumps(cgen.info_json(i))))
        for x, i in ((c, info), (c1, info1))
    ]
    to = renamed(*(x.bytewise for x in lifts))
    assert set(to.values()) >= {"song_step", "voice_level", "waveforms", "pattern", "pitch_less1"}
    for a, h in info["headers"].items():
        renamed(h, info1["headers"][a])
    renamed(*("".join([x.bytewise, *x.info["headers"].values()]) for x in lifts))
    assert h1 == info1["headers"][0]
    assert "word(pattern_ptr, " in c1 and "data_at(pattern, " in c1 and "pitch_less1[" in c1
    assert "waveforms_at2[" in c1 and "waveforms[" in c1
    plays(tmp_path, img, labels, c1, info1, 8)
    kinds = {x: (old.kind(x), new.kind(y)) for x, y in to.items() if not re.search("_[A-Z]+$", x)}
    assert all(a == b != "" for a, b in kinds.values()) and len(kinds) == 8
    assert new.kind("pattern") == "object" and new.kind("pattern_ptr") == "word"
    assert new.arrays["pitch_less1"].address == labels["freq"] - 1
    assert {a.address: a[1:3] for a in new.arrays.values()} == {
        a.address: a[1:3] for a in old.arrays.values()
    }
    at = {r["name"]: r for r in info1["layout"]}
    assert all(not r["kept"] and "why" not in r for r in at.values())
    assert at["waveforms"]["used"] == ["waveforms_at2", "waveforms"]
    assert at["pattern_ptr_lo"]["points"] == at["pattern_ptr_hi"]["points"] == ["pattern"]
    assert "layout" not in info


@pytest.mark.parametrize("opts", [{"compact": True}, {"placed": True}, {"proof": False}])
def test_only_names_change_in_each_form(prefix, tmp_path, opts):
    """So with byte arithmetic, blocks placed at their objects and no run facts."""
    labels, img, (c, h, _), (c1, h1, info) = translated(prefix, NOTES, opts, laid(tables, **opts))
    to = renamed(c + h, c1 + h1)
    assert "song_step" in to.values() and ("pattern_AT(" in c1) == ("placed" in opts)
    if "placed" in opts:
        assert info["placed"][0].popitem()[1]["object"] == "pattern"
    plays(tmp_path, img, labels, c1, info, 5)


def test_split_units_share_the_names(prefix):
    """The state's unit defines a named variable the header declares and play's unit reads."""
    _, _, (c, h, _), (c1, h1, _) = translated(
        prefix, NOTES, {"split": True}, laid(tables, split=True)
    )
    assert c.keys() == c1.keys()
    renamed("".join([*c.values(), h]), "".join([*c1.values(), h1]))
    assert "uint8_t song_step = song_step_INIT;" in c1["t_state.c"]
    assert "extern uint8_t song_step;" in h1 and "song_step" in c1["t_play.c"]


def test_two_songs_of_one_player_keep_one_c(prefix):
    """Other notes, patterns of other lengths and so data elsewhere: the same names."""
    songs = NOTES, SONG.format("3,9", "1,9,9", 2)
    (labels, _, (c, _, info)), (other, _, (c1, _, info1)) = (
        translated(prefix, src, laid(tables)) for src in songs
    )
    assert labels["p2"] != other["p2"] and info["headers"] != info1["headers"] and c == c1


def test_what_keeps_its_name_says_why(prefix, tmp_path):
    """A name the C has, halves the layout does not pair (one array has their word's name, and
    is named), elements in no order of the table's, a pointer from two tables that lead to two
    things, bytes no run accesses. It replays."""

    def odd(lb):
        return [
            (lb["step"], 1, "cgen"),
            (lb["gap"], 1, "unread"),
            (lb["level"], 5, "levels"),
            Table(lb["plo"], 3, "ptr_hi", points="low"),
            Table(lb["phi"], 3, "ptr_lo", points="high"),
            (lb["wave"], 1, "play"),
            Table(lb["freq"], 4, "pitch", before=1),
        ]

    labels, img, (c, h, _), (c1, h1, info) = translated(prefix, NOTES, {}, laid(odd))
    assert set(renamed(c, c1).values()) == {"cgen", "cgen_INIT", "pitch_less1"}
    renamed(c + h, c1 + h1)
    assert (
        re.search(r"word\((table\d+), ", c1)[1] in c
        and " ((const" in h1
        and "pitch_less1_lo" not in h1
    )
    plays(tmp_path, img, labels, c1, info, 5)
    at = {r["name"]: r for r in info["layout"]}
    assert at["cgen"]["used"] == ["cgen"] and not at["cgen"]["kept"]
    assert at["unread"]["why"] == "no run accesses it"
    assert list(at["levels"]["kept"].values()) == ["its elements are not the table's in order"]
    assert list(at["play"]["kept"].values()) == ["the C has the name"]
    why = [
        "the C joins it as half of a word the layout does not",
        "not every pointer to it is of a table that leads there",
    ]
    assert [*at["ptr_lo"]["kept"].values()] == [*at["ptr_hi"]["kept"].values()] == why


#: Play reads through two zero-page pointers init leaves, a byte on where its argument is 1.
POINTER = """
init:   CLC
        ADC #lo(data)
        STA $FB
        LDA #hi(data)
        STA $FC
        STA $FE
        LDA $FB
        STA $FD
        RTS
play:   LDY #0
        LDA ($FB),Y
        STA $C000
        INY
        LDA ($FD),Y
        STA $C001
        RTS
data:   .byte 1,2,3
end:
"""


def test_an_array_starting_below_its_table_is_not_its_neighbours(prefix):
    """Notes from 1 index the byte below their table and never read it: with no word of that in
    the layout the array has no name of the byte's."""
    _, _, (c, h, _), (c1, h1, info) = translated(
        prefix, NOTES, {}, lambda lb: {"layout": [(lb["before"], 1, "rest")]}
    )
    assert (c, h) == (c1, h1)
    [row] = info["layout"]
    assert [*row["kept"].values()] == ["it starts there and no run reaches the table by it"]


def test_a_pointer_names_what_it_leads_to(prefix):
    """A pointer in zero page is read as two bytes of a region, named for neither, and what it
    leads to is called what its layout says; a second such pointer's is numbered."""

    def two(points):
        return lambda _: {"layout": [Table(0xFB, 2, "ptr", points=points), (0xFD, 2, "other")]}

    _, _, (c, _, info), (c1, _, info1) = translated(prefix, POINTER, two(""), two("notes"))
    for row in info["layout"]:
        assert not row["used"] and re.search(r"the C reads it as bytes of R\d+$", row["why"])
    assert "data_at(O0_0, " in c and "data_at(notes, " in c1 and "O0_1" in c1
    assert info1["layout"][0]["points"] == ["notes"] and "why" not in info1["layout"][0]
    both = [Table(0xFB, 2, "ptr", points="notes"), Table(0xFD, 2, "other", points="notes")]
    _, _, (c, _, _) = translated(prefix, POINTER, lambda _: {"layout": both})
    assert "data_at(notes, " in c and "sequence_at(notes_2, " in c


#: Each of three voices reads its note through its own patched operand, then steps to the next.
VOICE = """
v{0}:     DEC wait+{0}
        BPL n{0}
        LDA #2
        STA wait+{0}
        LDX at{0}+1
        LDA plo,X
        STA op{0}+1
        LDA phi,X
        STA op{0}+2
at{0}:    LDA #0
        EOR #1
        STA at{0}+1
n{0}:     LDY wait+{0}
op{0}:    LDA p0,Y
        STA $C000+{0}
        JMP v{1}
"""
VOICES = "init:   RTS\nplay:   JMP v0\n" + "".join(VOICE.format(v, v + 1) for v in range(3)) + """
v3:     RTS
wait:   .byte 0,1,2
plo:    .byte lo(p0),lo(p1)
phi:    .byte hi(p0),hi(p1)
p0:     .byte 1,2,3
p1:     .byte 4,5,6
end:
"""


def test_each_voices_patched_pointer_names_one_pattern(prefix, tmp_path):
    """The operands the copies of a voice's code patch are a field an element a voice, named by
    the voices' stride, and what they point at by them."""

    def voices(lb):
        apart = lb["op1"] - lb["op0"]
        return [
            Table(lb["op0"] + 1, 3, "note_ptr_lo", apart, points="notes"),
            Table(lb["op0"] + 2, 3, "note_ptr_hi", apart, points="notes"),
            Table(lb["at0"] + 1, 3, "voice_step", apart),
        ]

    labels, img, (c, h, _), (c1, h1, info) = translated(prefix, VOICES, {}, laid(voices))
    renamed(c + h, c1 + h1)
    assert "sequence_at(notes, word(note_ptr, v1)" in c1 and "uint8_t voice_step[3]" in h1
    assert [r["points"] for r in info["layout"]] == [["notes"], ["notes"], []]
    plays(tmp_path, img, labels, c1, info, 5)


def test_a_patched_opcodes_states_go_by_its_name(prefix, tmp_path):
    img, labels, loaded = T.assemble(T.OPFLAGS)
    ents, states, name = T.starts(img, labels, ("init", "play"), 0)
    c, h, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        loaded=loaded,
        header="t.h",
        states=states,
        prologue=name,
        prefix=prefix,
        layout=[(labels["gate"], 1, "gate")],
    )
    assert "gate = " in c and info["state"]["opcodes"][labels["gate"]] == {
        "values": [0x60, 0xA9],
        "name": "gate",
        "enum": ["gate_RTS", "gate_LDA"],
    }
    T.play(tmp_path, c, h, img, labels, [("init", 0)] + [("play", 0)] * 20)


def test_a_stores_bound_goes_by_its_arrays_name(prefix):
    """The header's end of a declared array a store is kept in is named with it."""

    def named(lb):
        return short_dst(lb) | {"layout": [(lb["dst"], 3, "echo"), (lb["src"], 3, "source")]}

    _, _, (c, h, _), (c1, h1, info) = translated(prefix, STORES, short_dst, named)
    renamed(c + h, c1 + h1)
    assert "< echo_END" in c1 and "#define echo_END" in h1 and "source_OVERRUN" in h1
    assert [m["view"] for m in info["extents"]["mirrors"]] == []


@pytest.mark.parametrize(
    "rows, why",
    [
        ([(0, 1, "2nd")], "no C identifier"),
        ([(0, 1, "_low")], "no C identifier"),
        ([(0, 1, "é")], "no C identifier"),
        ([(0, 1, "while")], "reserved"),
        ([(0, 1, "bool")], "reserved"),
        ([(0, 1, "a"), (1, 1, "a")], "one name"),
        ([(4, 1, "a"), (4, 2, "b")], "one address"),
        ([Table(0, 1, "a", points="b"), (1, 1, "b")], "pointers'"),
        ([Table(0, 1, "a", points="O1_0")], "reserved"),
        ([(0, 0, "a")], "no such extent"),
        ([(0, 1, "a", 0)], "no such extent"),
        ([(3, 1, "a", 1, 4)], "no such extent"),
        ([(0xFFFE, 2, "a", 2)], "past"),
    ],
)
def test_a_malformed_layout_is_refused(rows, why):
    with pytest.raises(ValueError, match=why):
        Layout(rows)


@pytest.mark.parametrize(
    "name",
    "R0 C0 rdC0 B0 B0r B0_IX O0_1 V0_f00 S_1F S_I2 K_3 G_1C W_A00D7 MEM_K12 CODE_ORG CGEN_IX v1 rv0"
    " f2 table3 array0 pos1 freq_lo0 sweep0 acc0_lo word data_at sequence_at"
    " cursor_next word_join rd io_read trap x_ORG x_END_2"
    " x_at2 x_less3_lo x_x uint8_t section".split(),
)
def test_the_translations_own_names_are_reserved(name):
    with pytest.raises(ValueError, match="reserved"):
        Layout([(0, 1, name)])


def test_a_variables_last_byte_is_its_own_not_the_next_tables(prefix):
    """The third voice's byte lies right below a table the code may index from there."""

    def close(lb):
        return [
            Table(lb["at0"] + 1, 3, "voice_step", lb["at1"] - lb["at0"]),
            Table(lb["at2"] + 2, 1, "after", before=1),
        ]

    _, _, (_, _, info) = translated(prefix, VOICES, laid(close))
    assert [r["used"] for r in info["layout"]] == [["voice_step"], []]


def test_the_nearest_start_names_an_address():
    """Lengths may be no more than bounds: tables overlap, and one may start in another."""
    got = Layout([(0x10, 0x20, "a"), (0x18, 3, "b_lo", 4), Table(0x40, 8, "c", before=9)])

    def at(a):
        found = got.locate(a)
        return found and found[0].spelled(found[1])

    want = {
        0x10: "a",
        0x17: "a_at7",
        0x18: "b_lo",
        0x1C: "b_at1_lo",
        0x19: "a_at9",
        0x37: "c_less9",
    }
    assert {a: at(a) for a in want} == want and at(0x36) is None and at(0x48) is None

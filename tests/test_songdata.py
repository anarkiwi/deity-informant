"""Song-data invariance: one program lifted once from a song set of images that differ only in
the bytes its code reads as song data gives one ``.c``; only each song's ``.h`` differs
(docs/certified.md, *Song data*)."""

import dataclasses

import pytest
from pycparser import c_ast
from pycparser.c_generator import CGenerator

import test_cgen as T
from test_certified import started
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen, runfacts
from deity_informant.cgen import printer

#: A player stepping a position over a song's notes up to the song's length, playing an effect
#: where the song's mode is set, reading a pattern through the song's pattern pointer and
#: storing each note into a buffer the song's length may overrun.
PLAYER = """
init:   LDA #0
        STA pos
        LDA pat
        STA $FB
        LDA pat+1
        STA $FC
        RTS
play:   LDX pos
        LDA notes,X
        STA $C000
        STA buf,X
        LDA mode
        BEQ quiet
        LDA #$60
        STA $C001
quiet:  LDY #0
        LDA ($FB),Y
        STA $C002
        LDA fx
        STA $C003
        INX
        CPX len
        BCC keep
        LDX #0
keep:   STX pos
        RTS
pos:    .byte 0
buf:    .byte 0,0,0,0
fx:     .byte 7
mode:   .byte {mode}
len:    .byte {length}
pat:    .byte lo({pattern}),hi({pattern})
notes:  .byte {notes}
p0:     .byte 1,2
p1:     .byte 3,4
end:
"""

SONGS = {
    "short": {"mode": 0, "length": 3, "pattern": "p0", "notes": "1,2,3,4,5,6"},
    "long": {"mode": 1, "length": 6, "pattern": "p1", "notes": "9,8,7,6,5,4"},
    "mode": {"mode": 1, "length": 3, "pattern": "p0", "notes": "1,2,3,4,5,6"},
}


def lift(prefix, songs):
    """``(labels, {song: img}, (c, h, info))`` of :data:`PLAYER` lifted once from the song
    set ``songs``: each song's start states from both values of init's ``A``, labelled
    ``(song, A)``, with the run facts certified from all of them."""
    imgs, states = {}, []
    for song in songs:
        img, labels, loaded = T.assemble(PLAYER.format(**SONGS[song]))
        ents, own, name = started(img, labels, ("init", "play"), [0, 1])
        imgs[song] = img
        states += [dataclasses.replace(st, label=(song, st.label)) for st in own]
    img = imgs[songs[0]]
    facts, _ = runfacts.proven(img, [pc for pc, _ in ents], [T.W.IO], states=states)
    out = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        header="t.h",
        loaded=loaded,
        states=states,
        prologue=name,
        prefix=prefix,
        proof=facts,
    )
    return labels, imgs, out


def plays(tmp_path, labels, imgs, c, info, n):
    """``c`` from each start state's header on its song's image: init, then ``n`` calls."""
    for song, a in info["headers"]:
        calls = [("init", a)] + [("play", 0)] * n
        h = info["headers"][(song, a)]
        T.play(tmp_path / f"{song}{a}", c, h, imgs[song], labels, calls)


@pytest.mark.parametrize("other", ["long", "mode"])
def test_two_songs_of_one_player_give_one_c(prefix, tmp_path, other):
    """Songs that take another arm, overrun the buffer, point the pattern elsewhere or
    differ in their notes are one song set, lifted once from the union of their runs: one
    ``.c`` whichever song starts the set, a header each that differs, each playing as the
    original does."""
    labels, imgs, (c, _, info) = lift(prefix, ("short", other))
    _, _, (c1, _, _) = lift(prefix, (other, "short"))
    assert c == c1
    assert info["headers"][("short", 0)] != info["headers"][(other, 0)]
    plays(tmp_path, labels, imgs, c, info, 8)


def unrun(info):
    """The ``unrun`` traps of ``info``."""
    return [t for t in info["trap_info"].values() if t["kind"] == "unrun"]


def test_an_arm_no_run_of_one_song_takes_is_kept(prefix):
    """The effect only a set mode plays is in the ``.c`` of a song set holding a song that
    sets it; a set of the song that never sets it alone makes it a deopt."""
    _, _, (c, _, info) = lift(prefix, ("short", "mode"))
    assert "0xC001" in T.body_of(c, "play") and not unrun(info)
    _, _, (c, _, info) = lift(prefix, ("short",))
    assert "0xC001" not in T.body_of(c, "play") and len(unrun(info)) == 1


def test_a_guarded_store_in_a_condition_is_a_conditional_expression():
    """A store made only inside its object, among a condition's effects, prints as
    ``cond ? store : 0`` in the comma list; any other statement there is refused."""
    store = c_ast.Assignment("=", c_ast.ID("x"), c_ast.Constant("int", "1"))
    guarded = c_ast.If(c_ast.ID("ok"), c_ast.Compound([store]), None)
    [got] = printer._expressions([guarded])  # pylint: disable=protected-access
    assert CGenerator().visit(got) == "(ok) ? (x = 1) : (0)"
    with pytest.raises(AssertionError):
        printer._expressions([c_ast.If(c_ast.ID("ok"), store, store)])

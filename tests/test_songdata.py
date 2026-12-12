"""Song-data invariance: one program lifted from two images that differ only in the bytes its
code reads as song data gives one ``.c``; only the ``.h`` differs (docs/certified.md, *Song
data*)."""

import pytest
from pycparser import c_ast
from pycparser.c_generator import CGenerator

import test_cgen as T
from test_certified import plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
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


def lift(prefix, song):
    """``(labels, img, (c, h, info))`` of :data:`PLAYER` with ``song`` translated from both
    start states with its run facts."""
    return translated(prefix, PLAYER.format(**SONGS[song]), {})


@pytest.mark.parametrize("other", ["long", "mode"])
def test_two_songs_of_one_player_give_one_c(prefix, tmp_path, other):
    """Songs that take another arm, overrun the buffer, point the pattern elsewhere or
    differ in their notes give the same ``.c``; their headers differ, and each plays as
    the original does."""
    out = [lift(prefix, s) for s in ("short", other)]
    (_, _, (c0, h0, _)), (_, _, (c1, h1, _)) = out
    assert c0 == c1 and h0 != h1
    for k, (labels, img, (c, _, info)) in enumerate(out):
        plays(tmp_path / str(k), img, labels, c, info, 8)


def test_an_arm_no_run_of_one_song_takes_is_kept(prefix):
    """The effect only a set mode plays is in the ``.c`` of the song that never sets it."""
    _, _, (c, _, info) = lift(prefix, "short")
    assert "0xC001" in T.body_of(c, "play")
    assert not [t for t in info["trap_info"].values() if t["kind"] == "unrun"]


def test_a_guarded_store_in_a_condition_is_a_conditional_expression():
    """A store made only inside its object, among a condition's effects, prints as
    ``cond ? store : 0`` in the comma list; any other statement there is refused."""
    store = c_ast.Assignment("=", c_ast.ID("x"), c_ast.Constant("int", "1"))
    guarded = c_ast.If(c_ast.ID("ok"), c_ast.Compound([store]), None)
    [got] = printer._expressions([guarded])  # pylint: disable=protected-access
    assert CGenerator().visit(got) == "(ok) ? (x = 1) : (0)"
    with pytest.raises(AssertionError):
        printer._expressions([c_ast.If(c_ast.ID("ok"), store, store)])

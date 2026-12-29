"""The questions a lift's C answers without its spelling being known."""

import json

import pytest
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from awhbitahl import runfacts
from test_playloop import SWEEP, VOICES
from deity_informant import cgen
from deity_informant.cgen import lookaside, reader


@pytest.fixture(name="lifts", scope="module")
def fixture_lifts(prefix):
    """``{source: (labels, Lift, h)}``, each lift's ``info`` read back from its JSON."""
    out = {}
    for src in (VOICES, SWEEP):
        img, labels, loaded = T.assemble(src)
        c, h, info = cgen.translate(
            img,
            [(labels["entry"], "entry")],
            [T.W.IO],
            loaded=loaded,
            prefix=prefix,
            header="t.h",
            proof=runfacts.certify([bytes(img)], labels["entry"], [T.W.IO]),
        )
        out[src] = labels, reader.Lift(c, json.loads(json.dumps(cgen.info_json(info)))), h
    return out


def test_arrays_are_known_by_address_role_and_word(lifts):
    labels, lift, _ = lifts[VOICES]
    at = {a.address: a for a in lift.arrays.values()}
    lo, hi, rate = (at[labels[x]] for x in ("lo", "hi", "rate"))
    assert (lo.half, hi.half, rate.half) == ("lo", "hi", "") and lo.word == hi.word != ""
    assert (lo.role, hi.role, rate.role) == ("sweep", "sweep", "")
    assert lo.state and hi.state and not rate.state
    word = lift.words[lo.word]
    assert (lift.arrays[word.lo], lift.arrays[word.hi]) == (lo, hi)


def test_moves_name_where_amounts_and_values_come_from(lifts):
    """A word's rate is named by the array it is in, a reload by the byte it copies, and the
    halves of a word say what the word does."""
    labels, lift, _ = lifts[VOICES]
    ((word, pair),) = lift.words.items()
    move = lift.moves[word]
    assert (move.role, move.rates, move.by) == ("sweep", (-1, 1), (lift.place(labels["rate"]),))
    assert lift.place(labels["rate"] + 1) == (move.by[0][0], 1)
    assert move == lift.moves[pair.lo] == lift.moves[pair.hi]
    labels, lift, _ = lifts[SWEEP]
    name, offset = lift.place(labels["rate"])
    assert offset == 0 and lift.moves[name].source == (lift.place(labels["last"]),)
    assert lift.moves[name].loads and not lift.moves[lift.place(labels["way"])[0]].loads
    assert lift.place(0) == ("", 0)


def test_moves_of_bytes_alone_are_read(lifts):
    """An ``info`` whose moves hold no words says what it does of the bytes."""
    _, lift, _ = lifts[VOICES]
    cells = lift.info["state_moves"]["cells"]
    bare = reader.Lift(lift.c, lift.info | {"state_moves": {"cells": cells}})
    flags = [a for a in bare.arrays.values() if a.role == "flag"]
    assert flags and flags == [a for a in lift.arrays.values() if a.role == "flag"]


def test_each_name_has_a_kind(lifts):
    _, lift, _ = lifts[VOICES]
    kinds = {lift.kind(x) for x in lift.arrays}
    assert {x.partition("[")[0] for x in lift.info["state"]["vars"] if "[" in x} <= set(lift.arrays)
    assert kinds == {"state", "table"} and lift.kind(next(iter(lift.words))) == "word"
    assert [lift.kind(x) for x in ("R3", "C0", "rdC0", "B1", "O0_2", "v1", "nothing")] == [
        "region",
        "held",
        "reader",
        "block",
        "object",
        "",
        "",
    ]
    assert lift.kind("entry") == "function"


def test_the_bytewise_form_is_the_same_program(lifts, tmp_path):
    """No accessor is left, each line stays where it is, and both replay."""
    labels, lift, h = lifts[VOICES]
    assert any(f"{m}(" in lift.c for m in lookaside.MACROS)
    assert not any(f"{m}(" in lift.bytewise for m in lookaside.MACROS)
    assert lift.bytewise.count("\n") == lift.c.count("\n")
    img = T.assemble(VOICES)[0]
    for name, text in (("words", lift.c), ("bytes", lift.bytewise)):
        out = tmp_path / name
        out.mkdir()
        T.play(out, text, h, img, labels, T.entry_calls([0], 40))


def test_a_lift_with_no_words_reads_as_it_is():
    lift = reader.Lift("x = a[i] + 1;", {"words": {}})
    assert lift.bytewise == lift.c and not lift.words


def test_scalar_word_expands_without_a_word_table(lifts):
    _, lift, _ = lifts[SWEEP]
    assert not lift.words and "word_join(sweep_state0, sweep_state1)" in lift.c
    assert "(((uint16_t)(sweep_state1) << 8) | (sweep_state0))" in lift.bytewise
    assert "word_join(" not in lift.bytewise


def test_accessors_are_found_by_token():
    """One in an index is spelled out too; one a directive names is not."""
    c = "#define X word(w, 1)\nx = t[word(w,\n i)];\nword_set(w, f(1, 2), x);\n"
    lift = reader.Lift(c, {"words": {"w": ["a", "b"]}})
    assert lift.bytewise == (
        "#define X word(w, 1)\nx = t[(((uint16_t)b[i] << 8) | a[i])\n];\n"
        "a[f(1, 2)] = x; b[f(1, 2)] = x >> 8;\n"
    )
    one = reader.Lift("y = word_at(R0, 1 + i);", lift.info)
    assert one.bytewise == "y = (((uint16_t)R0[(1 + i) + 1] << 8) | R0[1 + i]);"
    far = reader.Lift("y = data_at(O0_1, word_at(R0, 0) + v2);", lift.info)
    assert far.bytewise == (
        "y = O0_1[(uint16_t)(((((uint16_t)R0[(0) + 1] << 8) | R0[0]) + v2) - O0_1_ORG)];"
    )
    rows = {"words": {}, "rows": {"row0": {"array": "t", "offset": 0, "stride": 16}}}
    row = reader.Lift("row0(i)->f00 = row_at(O0_1, row0(v)\n->f0A)->f02;", rows).bytewise
    assert row == "t[i] = O0_1[(uint16_t)((2 + (t[10 + (v)]\n)) - O0_1_ORG)];"
    nested = reader.Lift("y = word(w, word(w, 0));", lift.info).bytewise
    assert "word" not in nested and nested.count("a[0]") == 2


def test_patterns_link_the_held_rate_to_the_sweep(lifts):
    """The reader can follow the rate into the word after a JSON round trip."""
    labels, lift, _ = lifts[SWEEP]
    rate = lift.patterns[lift.place(labels["rate"])[0]]
    assert rate.kind == "rate_latch" and rate.consumers == (labels["lo"],)
    labels, lift, _ = lifts[VOICES]
    ((word, pair),) = lift.words.items()
    assert lift.patterns[word] == lift.patterns[pair.lo] == lift.patterns[pair.hi]

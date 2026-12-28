"""Normal forms of proven whole-state updates."""

import pytest

from deity_informant.cgen.patterns import recover


def loaded(value, **attrs):
    """A byte assigned an expression."""
    return {"role": "latch", "loads": True, "moves": [{"load": {"value": value}}], **attrs}


def test_strided_cursors_and_masked_words():
    """Stride counts updates even when a branch reloads or skips the cursor."""
    word = {"word": [{"cell": 4}, {"cell": 9}]}
    advance = {"add": [word, 6], "bits": 16}
    rows = recover(
        {
            "cells": {"1": {"role": "cursor", "reads": True, "steps": [-4], "sets": [0]}},
            "words": {"4": loaded({"and": [advance, 1023], "bits": 16}, high=9, reads=True)},
        }
    )
    assert (rows[1].stride, rows[1].modulus, rows[1].orbit) == (-4, 256, 64)
    assert rows[4] is rows[9]
    assert (rows[4].kind, rows[4].stride, rows[4].modulus, rows[4].orbit) == (
        "cursor",
        6,
        1024,
        512,
    )


def test_rate_latch_and_modulators():
    """One held value can feed both a voice's frequency and the shared filter."""
    rows = recover(
        {
            "cells": {
                4: {"role": "latch", "loads": True},
                8: {"role": "accumulator", "by": [4], "rates": [1], "regs": [0xD407, 0xD408]},
                9: {"role": "sweep", "by": [4], "rates": [-1, 1], "regs": [0xD415, 0xD416]},
                10: {"role": "latch", "regs": [0xD40B]},
                11: {"role": "counter", "steps": [-1], "reads": True, "regs": [0xD400]},
            }
        }
    )
    assert (rows[4].kind, rows[4].consumers) == ("rate_latch", (8, 9))
    assert rows[8].kind == rows[9].kind == "modulator"
    assert (rows[8].outputs, rows[9].outputs) == (("freq",), ("cutoff",))
    assert rows[10].kind == "register_latch" and rows[10].outputs == ("ctrl",)
    assert rows[11].kind == "cursor"


@pytest.mark.parametrize(
    "value,kind,update",
    [
        ({"and": [{"element": 3}, -65]}, "bit_latch", ("clear", 64)),
        ({"or": [{"element": 3}, -128]}, "bit_latch", ("set_bits", 128)),
        ({"xor": [{"element": 3}, 1]}, "bit_latch", ("toggle", 1)),
        ({"shift": [{"element": 3}, -1]}, "shift_register", ("shift", -1)),
        ({"sub": [0, {"element": 3}]}, "sign_flip", ("negate", 0)),
        ({"add": [{"add": [{"element": 3}, 1]}, 2]}, "counter", ("step", 3, 256)),
    ],
)
def test_element_updates(value, kind, update):
    row = recover({"elements": {3: loaded(value)}})[3]
    assert row.kind == kind and row.operations == (update,)


@pytest.mark.parametrize(
    "value",
    [
        {"and": [{"add": [{"cell": 3}, 1]}, 5]},
        {"add": [{"cell": 3, "seq": 4}, 1]},
        {"sub": [{"cell": 2}, 1]},
        {"or": [{"cell": 3}, {"cell": 2}]},
        {"and": [{"cell": 3}, 7], "bits": 16},
        {"either": [3, 4]},
    ],
)
def test_incomplete_or_unrelated_updates_remain_latches(value):
    row = recover({"cells": {3: loaded(value)}})[3]
    assert row.kind == "latch" and not row.operations and row.orbit is None


def test_unknown_update_prevents_uniform_stride():
    row = loaded({"add": [{"cell": 1}, 1]}, reads=True)
    row["moves"].append({"load": {}})
    rows = recover(
        {
            "cells": {
                1: row,
                2: {"role": "latch", "after": {"0": [1]}},
                3: {"role": "flag", "flips": [1]},
            }
        }
    )
    assert rows[1].kind == "selector" and rows[1].stride is None
    assert rows[2].kind == "finite_latch" and rows[3].kind == "flag"


def test_reloads_are_separate_from_the_cursor_stride():
    rows = recover(
        {
            "cells": {
                1: loaded({"stream": [4, 5]}),
                2: loaded({"element": 16, "at": 1}),
                3: loaded({"cell": 1}),
                4: loaded({"element": 17, "at": 2}, role="cursor", steps=[2], reads=True, sets=[0]),
            }
        }
    )
    assert [rows[x].kind for x in (1, 2, 3)] == ["stream_latch", "table_latch", "copy_latch"]
    assert rows[4].reloads == ("constant", "table")
    assert rows[4].stride == 2 and rows[4].orbit == 128


def test_word_halves_and_masked_identity_are_not_counted_as_advances():
    partial = loaded({"add": [{"cell": 9}, 1]}, high=10)
    partial["moves"][0]["half"] = "low"
    rows = recover(
        {
            "cells": {
                4: loaded({"and": [{"add": [{"cell": 4}, 16]}, 15]}),
                5: loaded(17),
                6: loaded({"cell": 7}, apart=True),
            },
            "words": {9: partial},
        }
    )
    assert all(p.stride is None for p in rows.values())
    assert rows[4].kind == "latch" and rows[5].reloads == ("constant",)

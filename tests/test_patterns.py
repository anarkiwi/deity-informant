"""Normal forms of proven whole-state updates."""

import pytest

from deity_informant.cgen.patterns import recover


def test_strided_cursors_and_masked_words():
    """Stride counts updates even when a branch reloads or skips the cursor."""
    rows = recover(
        {
            "cells": {"1": {"role": "cursor", "reads": True, "steps": [-4], "sets": [0]}},
            "words": {
                "4": {
                    "role": "latch",
                    "operations": [["step", 6, 1024]],
                    "high": 9,
                    "reads": True,
                    "loads": True,
                }
            },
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
    "op,kind",
    [
        ("clear", "bit_latch"),
        ("set_bits", "bit_latch"),
        ("toggle", "bit_latch"),
        ("shift", "shift_register"),
        ("negate", "sign_flip"),
    ],
)
def test_element_updates(op, kind):
    row = recover({"elements": {3: {"role": "latch", "loads": True, "operations": [[op, 1]]}}})[3]
    assert row.kind == kind and row.operations == ((op, 1),)


@pytest.mark.parametrize(
    "attrs", [{"apart": True}, {"loads": True}, {"loads": True, "reloads": ["copy", "unknown"]}]
)
def test_unknown_update_prevents_uniform_stride(attrs):
    row = {"role": "latch", "reads": True, "steps": [1], **attrs}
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
    cells = {
        a: {"role": "latch", "loads": True, "reloads": [kind]}
        for a, kind in enumerate(("stream", "table", "copy", "table"), 1)
    }
    cells[4].update(role="cursor", steps=[2], reads=True, sets=[0])
    rows = recover({"cells": cells})
    assert [rows[x].kind for x in (1, 2, 3)] == ["stream_latch", "table_latch", "copy_latch"]
    assert rows[4].reloads == ("constant", "table")
    assert rows[4].stride == 2 and rows[4].orbit == 128

"""Hardware group selectors and state array uses recovered from SSA."""

import pytest

import test_cgen as T
from test_atoms import voices
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from test_playloop import moves
from deity_informant.cgen.patterns import recover
from deity_informant.devices import Model


@pytest.mark.parametrize(
    "table,expected",
    [
        ("14,7,0", "TONE_V_CTRL(2 - a)"),
        ("7,0,14", "0xC004 + "),
    ],
)
def test_offset_permutation(prefix, tmp_path, table, expected):
    """Only an affine permutation is emitted directly in terms of the selector."""
    src = f"""
entry:  CMP #3
        BCS done
        TAY
        LDX offsets,Y
        LDA #$41
        STA $C004,X
done:   RTS
offsets: .byte {table}
end:
"""
    img, labels, loaded = T.assemble(src)
    c, h, _ = T.cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
        header="t.h",
        devices=Model({}, names=voices),
    )
    T.play(tmp_path, c, h, img, labels, T.entry_calls([0, 1, 2, 3]))
    assert f"io_write({expected}" in c


def test_indexed_position_is_a_cursor(prefix, tmp_path):
    """An element selected dynamically advances and indexes a second table."""
    src = """
entry:  INC tick
        LDA tick
        AND #3
        TAX
        LDY pos,X
        LDA table,Y
        STA $C000
        INY
        TYA
        AND #3
        STA pos,X
        RTS
tick:   .byte 0
pos:    .byte 0,1,2,3
table:  .byte 3,2,4,1
end:
"""
    labels, state = moves(prefix, tmp_path, src, gotos=None)
    row = recover(state)[labels["pos"]]
    assert (row.kind, row.stride, row.modulus) == ("cursor", 1, 4)


def test_word_reload_and_high_byte_consumer():
    """A rate word can feed an update through its high byte alone."""
    rows = recover(
        {
            "words": {
                1: {
                    "role": "latch",
                    "high": 2,
                    "loads": True,
                    "reloads": ["copy"],
                    "source": [8, 9],
                }
            },
            "cells": {4: {"role": "accumulator", "rates": [1], "by": [2], "regs": [0xD400]}},
        }
    )
    assert rows[1].reloads == ("copy",)
    assert rows[1].kind == "rate_latch" and rows[1].consumers == (4,)
    assert rows[4].kind == "modulator"

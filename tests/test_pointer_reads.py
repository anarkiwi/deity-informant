"""Reuse little-endian pointer reads only across disjoint promoted field stores."""

import pytest
from pycparser import c_parser
from pycparser.c_generator import CGenerator

from deity_informant.cgen import printer

WORD = "R0[0] | ((uint16_t)R0[1] << 8)"


def _render(store, pairs=("R0",), name="p"):
    src = f"typedef unsigned short uint16_t; void f(void) {{ {store} uint16_t {name} = {WORD}; }}"
    fn = c_parser.CParser().parse(src).ext[-1]
    printer._reuse_pointer_reads([fn], pairs, {"voice"})
    return CGenerator().visit(fn)


def test_adjacent_pointer_read():
    text = _render(f"voice[i] = bytes[7 + ({WORD})];")
    assert text.count("R0[0]") == 1
    assert text.index("uint16_t p") < text.index("voice[i] = bytes[7 + p]")


@pytest.mark.parametrize(
    "store",
    [
        f"R0[i] = bytes[{WORD}];",
        f"other[i] = bytes[{WORD}];",
        f"voice[i] = read({WORD});",
        f"voice[i++] = bytes[{WORD}];",
        f"voice[i] = bytes[{WORD}]; call();",
        f"voice[p] = bytes[{WORD}];",
    ],
)
def test_unsafe_store(store):
    assert _render(store).count("R0[0]") == 2


def test_unproven_pair():
    assert _render(f"voice[i] = bytes[{WORD}];", ()).count("R0[0]") == 2

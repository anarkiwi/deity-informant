"""A header's tables of literals are laid out as clang-format lays them out."""

import pytest
from wayward_eagle.c import format_c

from deity_informant.cgen import cnodes as cn


@pytest.mark.parametrize("width", [2, 4])
@pytest.mark.parametrize("name", ["R0_INIT", "B12_LONGER_NAME_INIT", "X" * 60])
def test_tables_are_laid_out_as_clang_format_does(name, width):
    """Every length about a row's end, between other macros and defined twice."""
    for n in [*range(1, 45), 300]:
        table = f"#define {name} {cn.hexes((i * 37 % 256 for i in range(n)), width)}"
        source = "\n".join(
            ["#ifdef A", table, "#else", f"{table}, 0x1234", "#endif", "#define N   (1+2)", ""]
        )
        assert cn.format_h(source) == format_c(source), n

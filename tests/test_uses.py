"""What the finished C names (:mod:`deity_informant.cgen.uses`)."""

from pycparser import c_ast

from deity_informant.cgen import cnodes as cn, uses


def test_the_names_of_the_c_give_what_the_header_and_runtime_hold():
    """An array, a view of one, a block's object, reader or index and a constant's name each
    count what defines them; an origin or length alone counts no array."""
    nodes = [
        cn.assign(cn.index("R3", cn.ident("R4_ORG")), cn.call("rdC2", cn.ident("v1"))),
        cn.call("wr", cn.ident("IMG_K12"), cn.index("table0", cn.ident("array1"))),
        cn.assign(cn.index("B1", cn.call("B1_IX", cn.ident("v2"))), cn.call("B5r", cn.ident("a"))),
        cn.call("O2_7_AT", cn.ident("C4_LEN"), cn.const(1)),
        c_ast.If(cn.ident("v3"), cn.call("trap", cn.const(0x12)), None),
    ]
    got = uses.of(nodes, {"table0": 6, "array1": ("held", 0)})
    assert {"R3", "B1", "array1"} <= got.writable and "table0" not in got.writable
    assert got == uses.Uses(
        writable=got.writable,
        regions={3, 6},
        checked={2},
        blocks={1, 2, 5},
        readers={5},
        written={1},
        objects={(2, 7)},
        helpers={"wr"},
        traps={0x12},
        symbols={"CODE", "IMG_ORG"},
    )
    assert not uses.of([cn.call("frob", cn.ident("R1_ORG"))], {}).regions

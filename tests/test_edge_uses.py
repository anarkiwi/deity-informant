"""Analysis of parallel values entering a loop."""

from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_unused import funcs_of, parsed

from deity_informant.cgen import playloop

BODY = """
  func.func @play(%cond: i1) -> i8 {
    %a = arith.constant 3 : i8
    %b = arith.constant 4 : i8
    %io = arith.constant -11264 : i16
    cf.br ^head(%a, %b, %a : i8, i8, i8)
  ^head(%x: i8, %y: i8, %z: i8):
    call @io_write(%io, %z) : (i16, i8) -> ()
    cf.cond_br %cond, ^exit, ^head(%z, %y, %x : i8, i8, i8)
  ^exit:
    return %y : i8
  }
"""


def test_latch_intervals(prefix):
    """Each column joins its own initial and carried values."""
    f = funcs_of(parsed(prefix, BODY))["play"]
    assert [f.iv(v) for v, _ in f.blocks[1].args] == [(3, 3), (4, 4), (3, 3)]


def test_forwarded_roles(prefix):
    """Repeated edge operands reach all their consumers, even across a back edge."""
    f = funcs_of(parsed(prefix, BODY))["play"]
    branch = f.blocks[0].ops[-1]

    def feeds(v):
        row = {"feeds": set(), "regs": set()}
        playloop._feeds(f, v, row)  # pylint: disable=protected-access
        return row["feeds"]

    a, b, _ = branch.args
    assert feeds(a) == {"io_data"}
    assert feeds(b) == {"result"}
    branch.args[2] = b
    f.index()
    assert feeds(b) == {"io_data", "result"}

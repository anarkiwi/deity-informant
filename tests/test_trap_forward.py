"""Only paths reaching a return contribute results to the caller."""

import numpy as np
import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import mlir, optimizer, regions


@pytest.mark.parametrize(
    "exit_path",
    [
        "call @trap(%id) : (i16) -> ()",
        "call @trap(%id) : (i16) -> ()\n      cf.br ^dead\n    ^dead:",
        "",
    ],
)
def test_forward_only_across_returning_paths(prefix, exit_path):
    """The other exit conflicts on every forwarded result unless its path traps."""
    source = f"""
    func.func private @trap(i16)
    func.func private @observe(i8, i8, i8, i8)
    func.func private @helper(%a: i8, %b: i8) -> (i8, i8, i8, i8) {{
      %id = arith.constant 9 : i16
      %k = arith.constant 7 : i8
      %sum = arith.addi %a, %b : i8
      %cond = arith.cmpi eq, %a, %k : i8
      cf.cond_br %cond, ^other, ^normal
    ^other:
      {exit_path}
      return %b, %a, %b, %sum : i8, i8, i8, i8
    ^normal:
      return %a, %sum, %sum, %k : i8, i8, i8, i8
    }}
    func.func @entry(%x: i8, %y: i8) {{
      %a, %b, %c, %d = call @helper(%x, %y) : (i8, i8) -> (i8, i8, i8, i8)
      call @observe(%a, %b, %c, %d) : (i8, i8, i8, i8) -> ()
      return
    }}
    """
    top = mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], source))
    mem = regions.Memory(bytes(65536), np.zeros(65536, dtype=bool), [], (0, 0))
    mod = optimizer.Module(top, mem)
    mod.prefix = prefix
    mod.drop_unused()
    helper, entry = mod.by_name["helper"], mod.by_name["entry"]
    call, observe = [o for o in entry.walk() if o.name == "func.call"]
    if exit_path:
        assert helper.gives == [1] and any(helper.traps(b) for b in helper.blocks)
        assert observe.args[:3] == [entry.blocks[0].args[0][0], *call.res, *call.res]
        assert entry.const_of(observe.args[3]) == 7
    else:
        assert helper.gives == [0, 1, 2, 3]
        assert observe.args == call.res


@pytest.mark.parametrize("other, forwarded", [("%b", False), ("%a", True)])
def test_result_through_recursive_swap(prefix, other, forwarded):
    """An exit through a recursive call must preserve the same formal on every path."""
    source = f"""
    func.func private @helper(%a: i8, %b: i8, %c: i1) -> i8 {{
      cf.cond_br %c, ^again, ^done(%a : i8)
    ^again:
      %stop = arith.constant false
      %r = call @helper({other}, %a, %stop) : (i8, i8, i1) -> i8
      cf.br ^done(%r : i8)
    ^done(%value: i8):
      return %value : i8
    }}
    func.func @entry(%x: i8, %y: i8, %flag: i1) -> i8 {{
      %r = call @helper(%x, %y, %flag) : (i8, i8, i1) -> i8
      return %r : i8
    }}
    """
    top = mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], source))
    mem = regions.Memory(bytes(65536), np.zeros(65536, dtype=bool), [], (0, 0))
    mod = optimizer.Module(top, mem)
    assert mod.forward() == forwarded
    entry = mod.by_name["entry"].blocks[0]
    call, ret = entry.ops
    assert ret.args == ([entry.args[0][0]] if forwarded else call.res)

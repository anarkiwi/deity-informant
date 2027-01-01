"""Table evaluation uses the physical address."""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np


from deity_informant.cgen import func, mlir


def _load():
    f = func.Func(
        mlir.parse(
            """"func.func"() <{function_type = (i8) -> i16, sym_name = "play"}> ({
            ^bb0(%voice: i8):
            %ram = "memref.get_global"() <{name = @M}> : () -> memref<65536xi8>
            %one = "arith.constant"() <{value = 1 : i8}> : () -> i8
            %base = "arith.constant"() <{value = 4096 : i16}> : () -> i16
            %wide = "arith.extui"(%voice) : (i8) -> i16
            %addr = "arith.addi"(%base, %wide) : (i16, i16) -> i16
            %idx = "arith.index_castui"(%addr) : (i16) -> index
            %off = "memref.load"(%ram, %idx) : (memref<65536xi8>, index) -> i8
            %delta = "arith.extui"(%off) : (i8) -> i16
            %sid = "arith.constant"() <{value = 54278 : i16}> : () -> i16
            %reg = "arith.addi"(%sid, %delta) : (i16, i16) -> i16
            "func.return"(%reg) : (i16) -> ()
            }) : () -> ()""",
            verify=False,
        ),
        None,
    )
    image = {0: 0, 1: 0, 2: 0, 4096: 14, 4097: 7, 4098: 0}
    f.mod = SimpleNamespace(known=Mock(side_effect=lambda _, at: image.get(at)))
    return f


def test_evaluate_uses_physical_table():
    f = _load()
    values = f.evaluate(f.blocks[0].ops[-1].args[0], {"%arg0": np.arange(3)}, {}, known=True)
    assert sorted(values) == [0xD406, 0xD40D, 0xD414]

"""A promoted record index must never select a byte from zero page."""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from deity_informant.cgen import func, mlir


def _load():
    f = func.Func(
        mlir.parse(""""func.func"() <{function_type = (i8) -> i16, sym_name = "play"}> ({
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
            }) : () -> ()"""),
        None,
    )
    image = {0: 0, 1: 0, 2: 0, 4096: 14, 4097: 7, 4098: 0}
    f.mod = SimpleNamespace(known=Mock(side_effect=lambda _, at: image.get(at)))
    return f, f.defs["%off"]


def test_evaluate_uses_physical_table_until_promotion():
    f, load = _load()
    f.kparam, f.kvals = "%voice", np.arange(3)
    assert f.addresses("%reg") == [0xD406, 0xD40D, 0xD414]
    f.mod.known.reset_mock()
    f.promoted[id(load)] = ("v", 0, 0, "%voice")
    f.at_number(load, "%voice")
    assert f.addresses("%reg") is None
    with pytest.raises(func.Unknown):
        f.evaluate("%reg", {"%voice": f.kvals}, {}, known=True)
    f.mod.known.assert_not_called()
    assert f.evaluate("%reg", {"%off": 14}, {}, known=True) == 0xD414


def test_constant_record_number_supplies_neither_name_nor_byte_hull():
    f, load = _load()
    f.promoted[id(load)] = ("v", 0, 0, "%one")
    f.at_number(load, "%one")
    assert f.named(load) is None
    assert f.iv("%off") == (0, 255)
    f.mod.known.assert_not_called()

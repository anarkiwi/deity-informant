"""Indexed device operands require a stable byte-to-register correspondence."""

from types import SimpleNamespace

import pytest
from deity_informant_emitc import Options, Semantics, emit

from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_portable_words import _execute
from deity_informant.cgen import mlir, portable_devices, portable_units
from deity_informant.devices import Named


def _name(address):
    if 4096 <= address < 4102:
        lane = address % 2
        return Named(("PAIR_LO", "PAIR_HI")[lane], (address - 4096) // 2, 4096 + lane, 2, "slot")
    return None


_MODULE = """
memref.global "private" constant @offsets : memref<3xi8> = dense<[0, 2, 4]>
memref.global @cache : memref<6xi8> = dense<0>
func.func private @io_write(i16,i8)
func.func private @io_bus_read(i16) -> i8
func.func @play(%s:i8,%v:i16) {
  %table = memref.get_global @offsets : memref<3xi8>
  %buffer = memref.get_global @cache : memref<6xi8>
  %i = arith.index_castui %s:i8 to index
  %offset = memref.load %table[%i]:memref<3xi8> loc("tables:15")
  %wide = arith.extui %offset:i8 to i16
  %one = arith.constant 1:i8
  %row = arith.shli %s,%one:i8
  %next = arith.constant 1:i16
  %base = arith.extui %row:i8 to i16
  %adjacent = arith.addi %base,%next:i16
  %high = arith.index_castui %adjacent:i16 to index
  %low = arith.index_castui %row:i8 to index
  %port = arith.constant 4096:i16
  %port2 = arith.constant 4097:i16
  %a = arith.addi %wide,%port2:i16
  %b = arith.addi %wide,%port:i16
  %bits = arith.constant 8:i16
  %upper = arith.shrui %v,%bits:i16
  %hi = arith.trunci %upper:i16 to i8
  %lo = arith.trunci %v:i16 to i8
  memref.store %hi,%buffer[%high]:memref<6xi8>
  %bus = func.call @io_bus_read(%a):(i16)->i8
  func.call @io_write(%a,%hi):(i16,i8)->() loc("first")
  memref.store %lo,%buffer[%low]:memref<6xi8>
  %bus2 = func.call @io_bus_read(%b):(i16)->i8
  func.call @io_write(%b,%lo):(i16,i8)->() loc("second")
  return
}
"""


def _emit(prefix, text=_MODULE, *, images=(bytes([0, 2, 4]),), writes=()):
    ops = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], text)).regions[0][0].ops
    f = mlir.Values(ops[-1].regions[0])
    access = next(op for op in f.walk() if op.name == "memref.load")
    access.view_id = 15
    mod = SimpleNamespace(
        funcs=[f],
        storage={access: SimpleNamespace(name="offsets", low=0)},
        path_accesses={(0, True): writes},
        slices={15: (0, ())},
    )
    tables = portable_devices.offsets(mod, images, lambda *_: (0, 1, 2))
    semantics = Semantics(records={"cache": ("channels", ("lo", "hi"))})
    portable_devices.recover(ops, semantics, tables, _name)
    return emit(portable_units._module(ops), semantics=semantics, options=Options(group_state=True))


def test_interleaved_effect_order(prefix, tmp_path):
    result = _emit(prefix)
    assert "write_pair_hi_lo(" in result.source
    assert "io_write(PAIR_HI(slot)" in result.source
    assert "io_write(PAIR_LO(slot)" in result.source
    assert any('"second"' in loc for line in result.source_map.values() for loc in line)
    _execute(
        tmp_path,
        result,
        """
        static unsigned phase, word, slot;
        uint8_t io_bus_read(uint16_t at) {
            assert(phase==0 || phase==2);
            assert(at==4096+2*slot+(phase==0));
            assert(mlir_state.channels[slot].hi==(word>>8));
            assert(mlir_state.channels[slot].lo==(phase==0?0:(word&255)));
            ++phase;
            return 0;
        }
        void io_write(uint16_t at, uint8_t value) {
            assert(phase==1 || phase==3);
            assert(at==4096+2*slot+(phase==1));
            assert(value==(phase==1?word>>8:word&255));
            ++phase;
        }
        int main(void) {
            for(slot=0;slot<3;++slot) for(word=0;word<65536;++word) {
                mlir_state.channels[slot].lo=0;
                phase=0;
                play(slot,word);
                assert(phase==4);
            }
        }
    """,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"images": (bytes([0, 4, 2]),)},
        {"images": (bytes([0, 2, 4]), bytes([0, 4, 2]))},
        {"writes": (1,)},
        {"text": _MODULE.replace("tables:15", "tables:22")},
    ],
)
def test_unproven_selector(prefix, changes):
    source = _emit(prefix, **changes).source
    assert "PAIR_HI(" not in source and "write_pair_hi_lo(" not in source


@pytest.mark.parametrize(
    "change",
    [
        ("(%b,%lo)", "(%b,%hi)"),
        ("(%b,%lo)", "(%b,%bus)"),
        ("  %bus2 =", "  func.call @io_write(%a,%lo):(i16,i8)->()\n  %bus2 ="),
    ],
)
def test_distinct_values_and_interference(prefix, change):
    source = _emit(prefix, _MODULE.replace(*change)).source
    assert "PAIR_HI(" in source and "write_pair_hi_lo(" not in source


def test_shared_accessor_preserves_each_origin(prefix):
    source = (
        _MODULE
        + "func.func @again"
        + _MODULE.split("func.func @play")[1].replace('"first"', '"again"')
    )
    ops = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], source)).regions[0][0].ops
    semantics = Semantics(records={"cache": ("channels", ("lo", "hi"))})
    tables = {15: ("offsets", 0, ((0, 0), (1, 2), (2, 4)))}
    origins = portable_devices.recover(ops, semantics, tables, _name)
    assert any(
        any('"first"' in x for x in locs) and any('"again"' in x for x in locs)
        for locs in origins.values()
    )
    assert list(semantics.parameters) == ["write_pair_hi_lo"]
    calls = [
        op.prop("callee")
        for fn in ops
        if fn.prop("sym_name") in ("play", "again")
        for op in mlir.Values(fn.regions[0]).walk()
        if op.prop("callee")
    ]
    assert calls.count("@write_pair_hi_lo") == 2

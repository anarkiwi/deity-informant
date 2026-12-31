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


_CALLS = """
func.func private @io_write(i16,i8)
func.func private @put(%offset:i8,%value:i8){
  %wide = arith.extui %offset:i8 to i16
  %port = arith.constant 4096:i16
  %a = arith.addi %wide,%port:i16
  %v = arith.xori %value,%offset:i8
  func.call @io_write(%a,%v):(i16,i8)->()
  return
}
func.func private @relay(%offset:i8, %value:i8) {
  func.call @put(%offset,%value):(i8,i8)->()
  return
}
func.func @play(%arg:i8) {
  %fixed = arith.constant 5000:i16
  %zero = arith.constant 0:i8
  %two = arith.constant 2:i8
  %four = arith.constant 4:i8
  func.call @relay(%zero,%arg):(i8,i8)->()
  func.call @relay(%two,%arg):(i8,i8)->()
  func.call @put(%four,%arg):(i8,i8)->()
  func.call @io_write(%fixed,%four):(i16,i8)->()
  return
}
"""


def _calls(prefix, source, names=_name):
    text = mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], source)
    ops = mlir.parse(text).regions[0][0].ops
    hints = Semantics(parameters={"put": ("x", "value"), "relay": ("x", "value")})
    portable_devices.recover(ops, hints, {}, names)
    return emit(portable_units._module(ops), semantics=hints)


def test_private_calls_keep_byte_uses(prefix, tmp_path):
    """Constants with unrelated uses retain the offset, including through a relay."""
    result = _calls(prefix, _CALLS)
    assert "io_write(PAIR_LO(slot)" in result.source
    assert "relay(1u," in result.source and "put(2u," in result.source
    assert "put(slot, value)" in result.source
    _execute(
        tmp_path,
        result,
        """
        static unsigned phase, value;
        void io_write(uint16_t at, uint8_t v) {
            if (phase == 3) {
                assert(at == 5000 && v == 4);
            } else {
                assert(at == 4096 + 2*phase && v == (value ^ (2*phase)));
            }
            ++phase;
        }
        int main(void) {
            for (value=0; value<256; value++) {
                phase=0;
                play(value);
                assert(phase == 4);
            }
        }
    """,
    )


@pytest.mark.parametrize(
    "change",
    [
        ("@relay(%two,", "@relay(%arg,"),
        ("private @relay", "@relay"),
        ("private @put", "@put"),
        ("constant 4:i8", "constant 3:i8"),
        ("constant 4:i8", "constant 6:i8"),
    ],
)
def test_unknown_call_edge_blocks_component(prefix, change):
    result = _calls(prefix, _CALLS.replace(*change))
    assert "PAIR_LO(" not in result.source
    assert "put(uint8_t x," in result.source


def test_incompatible_forwarded_groups(prefix):
    """Two families with different spacing cannot share a selector."""
    source = _CALLS.replace(
        "  func.call @put(%offset",
        """
      %b = arith.constant 8192:i16
      %w = arith.extui %offset:i8 to i16
      %d = arith.addi %w,%b:i16
      func.call @io_write(%d,%value):(i16,i8)->()
      func.call @put(%offset""",
    )

    def names(address):
        if 8192 <= address <= 8196:
            return Named("PORT", address - 8192, 8192, 1, "slot")
        return _name(address)

    result = _calls(prefix, source, names)
    assert "PAIR_LO(" not in result.source and "PORT(" not in result.source

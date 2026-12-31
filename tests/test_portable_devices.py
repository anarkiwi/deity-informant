"""Indexed device operands require a stable byte-to-register correspondence."""

from types import SimpleNamespace

import numpy as np
import pytest
from deity_informant_emitc import Flow, Options, Semantics, emit

from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_portable_words import _execute
from deity_informant.cgen import (
    mlir,
    portable_devices,
    portable_inventory,
    portable_units,
    portable_views,
)
from deity_informant.devices import Named, ValuePart


def _name(address):
    if 4096 <= address < 4102:
        lane = address % 2
        return Named(
            ("PAIR_LO", "PAIR_HI")[lane],
            (address - 4096) // 2,
            4096 + lane,
            2,
            "slot",
            ValuePart("PAIR", 16, 8 * lane, 255),
        )
    return None


def test_flow_sources_and_outputs():
    """Only canonical, unambiguous ordinary writes contribute a register role."""
    names = {
        4098: _name(4098),
        4099: _name(4099),
        4100: _name(4098),
        4101: Named("CONTROL", None, 4101),
        4102: Named("CONTROL", None, 4102),
        4103: Named("MODE", None, 4103),
    }
    io = np.zeros(65536, dtype=bool)
    io[4098:4104] = True
    mod = SimpleNamespace(mem=SimpleNamespace(io=io), proof=None)
    layout = SimpleNamespace(storage={"data": "steps"}, views={"phase": 100})
    hints = portable_inventory.semantics(mod, SimpleNamespace(names=names.get), layout)
    assert hints.flow.outputs == {
        ("io_write", 0, 1): {4098: "pair_lo", 4099: "pair_hi", 4103: "mode"}
    }
    assert hints.addresses["io_bus_write", 0][4098] == "PAIR_LO1"
    assert hints.flow.storage == {"steps"}
    assert hints.flow.views == {"phase"}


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


def test_device_cleanup_keeps_unused_load_and_effects(prefix):
    ops = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], _MODULE)).regions[0][0].ops
    fn = mlir.Values(ops[-1].regions[0])
    load = next(op for op in fn.walk() if op.name == "memref.load")
    load.view_id = 15
    tables = {15: ("offsets", 0, ((0, 0), (1, 2), (2, 4)))}
    semantics = Semantics(records={"cache": ("channels", ("lo", "hi"))})
    portable_devices.recover(ops, semantics, tables, _name)
    fn.index()
    assert load in fn.walk() and load.res[0] not in fn.users
    calls = [op.prop("callee") for op in fn.walk() if op.name == "func.call"]
    assert calls == ["@write_pair_hi_lo"]
    body = next(op for op in ops if op.prop("sym_name") == "write_pair_hi_lo")
    effects = [
        op.prop("callee")
        for op in body.regions[0][0].ops
        if op.prop("callee") in ("@io_bus_read", "@io_write")
    ]
    assert effects == ["@io_bus_read", "@io_write"] * 2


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
    semantics = Semantics(records={"cache": ("channels", ("lo", "hi"))}, flow=Flow())
    tables = {15: ("offsets", 0, ((0, 0), (1, 2), (2, 4)))}
    origins = portable_devices.recover(ops, semantics, tables, _name)
    assert any(
        any('"first"' in x for x in locs) and any('"again"' in x for x in locs)
        for locs in origins.values()
    )
    assert list(semantics.parameters) == ["write_pair_hi_lo"]
    assert semantics.sinks["write_pair_hi_lo", 0] == "slot"
    assert semantics.sinks["write_pair_hi_lo", 1] == "pair"
    assert not semantics.flow.weak
    calls = [
        op.prop("callee")
        for fn in ops
        if fn.prop("sym_name") in ("play", "again")
        for op in mlir.Values(fn.regions[0]).walk()
        if op.prop("callee")
    ]
    assert calls.count("@write_pair_hi_lo") == 2


def test_row_operand_has_no_device_role(prefix):
    source = _MODULE.replace("%row = arith.shli %s,", "%row = arith.shli %other,").replace(
        "@play(%s:i8,", "@play(%s:i8,%other:i8,"
    )
    ops = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], source)).regions[0][0].ops
    hints = Semantics(records={"cache": ("channels", ("lo", "hi"))}, flow=Flow())
    tables = {15: ("offsets", 0, ((0, 0), (1, 2), (2, 4)))}
    portable_devices.recover(ops, hints, tables, _name)
    name = "write_pair_hi_lo"
    assert hints.parameters[name] == ("slot", "record_index", "pair")
    assert hints.flow.weak == {(name, 1)}
    assert (name, 1) not in hints.sinks
    assert hints.sinks[name, 2] == "pair"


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


def test_selector_parameters_and_offsets_are_proven(prefix):
    text = mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], _CALLS)
    ops = mlir.parse(text).regions[0][0].ops
    params = {name: ("x", "a") for name in ("put", "relay")}
    flow = Flow(weak={(fn, i) for fn in params for i in range(2)})
    hints = Semantics(parameters=params, flow=flow)
    portable_devices.recover(ops, hints, {}, _name)
    assert flow.weak == {("put", 1), ("relay", 1)}
    assert flow.origins == {"offset:put:0", "offset:relay:0"}
    assert hints.values["offset:put:0"] == "slot_offset"
    assert hints.parameters["put"] == ("slot", "a")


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


def _ports(width, split):
    return {
        400: Named("FIRST", None, 400, part=ValuePart("FIELD", width, 0, (1 << split) - 1)),
        901: Named(
            "OTHER", None, 901, part=ValuePart("FIELD", width, split, (1 << (width - split)) - 1)
        ),
    }


_FIELD = """
func.func private @io_write(i16,i8)
func.func @play(%v:i16) {
    %a = arith.constant 400:i16
    %b = arith.constant 901:i16
    %shift = arith.constant SPLIT:i16
    %mask = arith.constant LOW:i8
    %raw = arith.trunci %v:i16 to i8
    %low = arith.andi %raw,%mask:i8
    %upper = arith.shrui %v,%shift:i16
    %byte = arith.trunci %upper:i16 to i8
    %keep = arith.constant HIGH:i8
    %high = arith.andi %byte,%keep:i8
    func.call @io_write(%a,%low):(i16,i8)->()
    func.call @io_write(%b,%high):(i16,i8)->()
    return
}
"""


@pytest.mark.parametrize(
    "width,split,low,high,packed",
    [
        (12, 8, 255, 15, True),
        (12, 8, 255, 255, True),
        (11, 3, 7, 255, True),
        (11, 3, 255, 255, False),
        (16, 8, 255, 127, False),
    ],
)
def test_observable_bits(prefix, tmp_path, width, split, low, high, packed):
    source = _FIELD.replace("SPLIT", str(split)).replace("LOW", str(low)).replace("HIGH", str(high))
    result = _calls(prefix, source, _ports(width, split).get)
    assert ("write_field_io_only_lo_hi(" in result.source) == packed
    _execute(
        tmp_path,
        result,
        f"""
        static unsigned phase, word;
        void io_write(uint16_t at, uint8_t value) {{
            assert(at==(phase?901:400));
            assert(value==(phase?(word>>{split})&{high}:word&{low}));
            ++phase;
        }}
        int main(void) {{
            for(word=0;word<65536;++word) {{
                phase=0;
                play(word);
                assert(phase==2);
            }}
        }}
    """,
    )


def test_bit_congruence(prefix, tmp_path):
    source = (
        _FIELD.replace("SPLIT", "8")
        .replace("LOW", "255")
        .replace("HIGH", "255")
        .replace(
            "%raw = arith.trunci %v",
            """
    %constant = arith.constant 27421:i16
    %left = arith.xori %constant,%v:i16
    %right = arith.xori %v,%constant:i16
    %raw = arith.trunci %left""",
        )
        .replace("shrui %v", "shrui %right")
    )
    result = _calls(prefix, source, _ports(16, 8).get)
    assert "write_field_io_only_lo_hi(" in result.source
    assert result.source.count("^") == 1
    _execute(
        tmp_path,
        result,
        """
        static unsigned phase, word;
        void io_write(uint16_t at, uint8_t value) {
            assert(at==(phase?901:400));
            assert(value==(((word^27421) >> (phase*8)) & 255));
            ++phase;
        }
        int main(void) {
            for(word=0;word<65536;++word) {
                phase=0;
                play(word);
                assert(phase==2);
            }
        }
    """,
    )


def test_requires_matching_metadata(prefix):
    source = _FIELD.replace("SPLIT", "8").replace("LOW", "255").replace("HIGH", "255")
    ports = _ports(16, 8)
    ports[400] = ports[400]._replace(name="PAIR_LO")
    for part in (None, ValuePart("FIELD", 16, 8, 15), ValuePart("OTHER", 16, 8, 255)):
        ports[901] = ports[901]._replace(name="PAIR_HI", part=part)
        assert "write_field" not in _calls(prefix, source, ports.get).source
    source = source.replace("400:i16", "4096:i16").replace("901:i16", "4099:i16")
    assert "write_pair" not in _calls(prefix, source).source


def test_interleaved_load_is_not_hoisted(prefix, tmp_path):
    source = _MODULE.partition("  %bits =")[0] + """
      %x = memref.load %buffer[%high]:memref<6xi8> loc("tables:99")
      func.call @io_write(%a,%x):(i16,i8)->()
      %y = memref.load %buffer[%low]:memref<6xi8>
      func.call @io_write(%b,%y):(i16,i8)->()
      return
    }
    """
    result = _emit(prefix, source)
    assert "write_pair_from_state_hi_lo(" in result.source
    assert sum('"tables:99"' in x for labels in result.source_map.values() for x in labels) == 1
    _execute(
        tmp_path,
        result,
        """
        static unsigned phase;
        void io_write(uint16_t at, uint8_t value) {
            assert(at==(phase?4098:4099));
            assert(value==(phase?42:0));
            mlir_state.channels[1].lo=42;
            ++phase;
        }
        int main(void) {
            play(1,0);
            assert(phase==2);
        }
    """,
    )
    escaped = source.replace(
        "      return", "      memref.store %x,%buffer[%low]:memref<6xi8>\n      return"
    )
    assert "write_pair" not in _emit(prefix, escaped).source


def test_fixed_slots_share_accessor(prefix, tmp_path):
    source = _FIELD.replace("SPLIT", "8").replace("LOW", "255").replace("HIGH", "255")
    source = source.replace("400:i16", "4096:i16").replace("901:i16", "4097:i16")
    source = source.replace(
        "    return",
        """
    %other = arith.constant 4100:i16
    %last = arith.constant 4101:i16
    func.call @io_write(%other,%low):(i16,i8)->()
    func.call @io_write(%last,%high):(i16,i8)->()
    return""",
    )
    result = _calls(prefix, source)
    assert "write_pair_io_only_lo_hi(0u," in result.source
    assert "write_pair_io_only_lo_hi(2u," in result.source
    _execute(
        tmp_path,
        result,
        """
        static unsigned phase;
        void io_write(uint16_t at, uint8_t value) {
            assert(at==4096+(phase/2)*4+(phase%2));
            assert(value==(phase%2?0x45:0x67));
            ++phase;
        }
        int main(void) {
            play(0x4567);
            assert(phase==4);
        }
    """,
    )


def test_word_through_transfer_join(prefix):
    source = """
    func.func private @io_write(i16,i8)
    func.func @play(%lo:i8,%hi:i8,%cond:i1) {
      %a = arith.constant 4096:i16
      %b = arith.constant 4097:i16
      %bits = arith.constant 8:i16
      %value = func.call @pack(%lo,%hi):(i8,i8)->i16
      cf.cond_br %cond, ^step, ^exit(%lo,%hi:i8,i8)
    ^step:
      %sum = arith.addi %value,%value:i16
      %shifted = arith.shrui %sum,%bits:i16
      %high = arith.trunci %shifted:i16 to i8
      %low = arith.trunci %sum:i16 to i8
      cf.br ^exit(%low,%high:i8,i8)
    ^exit(%x:i8,%y:i8):
      func.call @io_write(%a,%x):(i16,i8)->()
      func.call @io_write(%b,%y):(i16,i8)->()
      return
    }
    """
    text = mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], portable_views._join("pack") + source)
    ops = mlir.parse(text).regions[0][0].ops
    portable_devices.recover(ops, Semantics(), {}, _name)
    play = mlir.Values(next(op for op in ops if op.prop("sym_name") == "play").regions[0])
    assert [t for _, t in play.blocks[-1].args] == ["i16"]
    assert sum(op.prop("callee") == "@pack" for op in play.walk()) == 1
    assert not any(op.name == "arith.trunci" for op in play.walk())

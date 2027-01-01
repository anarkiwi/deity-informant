"""Inventory of certified machine accesses and their emitted device operations."""

import json
from types import SimpleNamespace

import pytest
from retrochipmap import Model, Named

import test_cgen as cg
from test_cell_reach import INPUT_RETURN

from test_certified import proof, started, translated
from test_certified_scope import POINTED
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_portable_storage import LANES, WINDOW
from test_unused import funcs_of, parsed
from deity_informant.cgen.access import AccessFacts
from deity_informant.smc.metrics import recovery
from deity_informant import cgen
from deity_informant.cgen import inventory, portable, portable_inventory as inv
from deity_informant.cgen import portable_records
from deity_informant.cgen.layout import Layout, Table
from deity_informant.cgen.program import Program


def _named(addr):
    if 0xC000 <= addr < 0xC010:
        return Named("TEST_DATA", (addr - 0xC000) // 2, addr & 0xC001, 2)
    if addr == 0xC010:
        return Named("TEST_MODE", None, addr)
    return None


MODEL = Model({}, mirrors=((0xC000, 0xC080, 32),), names=_named)


@pytest.fixture(name="audit")
def fixture_audit(prefix):
    """Collect evidence from a real translation using the public hook."""

    def run(source, **kw):
        with inventory.collect():
            labels, _, *units = translated(prefix, source, kw)
        report = units[0][2]["inventory"]
        json.dumps(report)
        return labels, report

    return run


def test_storage_roles(audit):
    labels, report = audit(LANES)
    first = labels["field"]
    counts = recovery(report)
    assert counts["mutable_globals"] == 1
    assert counts["mutable_bytes"] == 4
    assert counts["indexed_accesses_without_storage_identity"] == 0
    assert counts["lookup_accesses"] == 3
    assert counts["mutable_indexed_accesses"] == 2
    assert counts["cell_accesses"] == 1
    for table in report["semantic"]["tables"]:
        storage = table["storage"]
        if storage["kind"] == "cell":
            assert storage["offset"] == 1
        if storage["kind"] == "state":
            assert storage["stride"] == 7
            assert storage["base"] == first
            assert storage["offset"] == 0
    assert len(report["io"]) == 2
    assert "io/raw" in report["signatures"]
    assert "modes/region/unknown/abs+absy" in report["signatures"]
    for layout in report["layouts"]:
        assert (layout["mutable_globals"], layout["mutable_bytes"]) == (1, 4)
        assert layout["unclassified"] == []
        rows = {r["address"]: r for r in layout["storage"].values()}
        root = layout["storage"]["mlir_state"]
        assert root["bytes"] == 4 and root["kind"] == "struct"
        members = [r for r in layout["storage"].values() if r["kind"] == "field"]
        assert [m["offset"] for m in members] == [0, members[0]["bytes"]]
        assert all(m["backing"] == "mlir_state" for m in members)
        assert set(root["roles"]) == set().union(*(m["roles"] for m in members))
        field = rows[first]
        assert field["addresses"] == [first, first + 7, first + 14]
        assert field["role_addresses"]["io_data_store_data"] == [first + 7]
        assert field["functions"] == ["play"]
        assert rows[labels["cursor"]]["roles"] == ["predicate_selector_store_data"]
    accesses = report["region_uses"]
    assert not any(use["raw"] for use in accesses)
    (read,) = [r for r in accesses if r["index"] == 1]
    assert read["origins"][0]["targets"] == [first + 7]
    assert read["basis"] == "storage"


def test_state_windows(audit):
    labels, report = audit(WINDOW.replace("$C000", "$C010"), devices=MODEL)
    assert [(r["form"], r["group"]) for r in report["io"]] == [("named", "TEST_MODE")]
    assert "io/named" in report["signatures"]
    assert recovery(report)["object_accesses"] == 1
    for i, layout in enumerate(report["layouts"]):
        (window,) = [r for r in layout["storage"].values() if "runs" in r]
        start = labels["bytes"] + 8 * i
        assert window["runs"] == [[start, start + 4]]
        assert window["bytes"] == 4 and not window["mutable"]


def test_device_fields(audit):
    source = LANES.replace("STA $C000", "STA $C000,Y").replace("STA $C001", "STA $C001,Y")
    _, report = audit(source.replace("0,7,14", "0,2,4"), devices=MODEL)
    assert {r["form"] for r in report["io"]} == {"field"}
    assert {r["targets"] for r in report["io"]} == {
        (0xC000, 0xC002, 0xC004),
        (0xC001, 0xC003, 0xC005),
    }
    _, report = audit(source, devices=MODEL)
    assert {r["form"] for r in report["io"]} == {"bank"}


def test_device_bounds():
    model = MODEL.with_banks(0xC000, 32, (0xC100,))
    program = SimpleNamespace(names=model.names, banks=inv.banks(model))
    register = inv._register  # pylint: disable=protected-access
    assert register(program, [0xC000], None) == ("group", "TEST_DATA")
    assert register(program, [0xC100, 0xC102], None) == ("field", "TEST2_DATA")
    assert register(program, [], (0xC020, 0xC03F)) == ("bank", "TEST")
    assert register(program, [0xC000, 0xC100], None) == ("raw", None)
    assert register(program, [], (0xBFFF, 0xC000)) == ("raw", None)


def test_volatile_return_guard(prefix):
    img, labels, loaded = cg.assemble(INPUT_RETURN)
    with inventory.collect():
        code, _, info = cg.translate(prefix, img, labels, loaded, sensitive=(0xC0FF,))
    assert "read_bus_window(uint16_t address)" in code and "io_bus_read(" in code
    io = info["inventory"]["io"]
    guards = [x for x in io if x["form"] == "volatile_window"]
    assert guards and all(x["access_role"] == "bus" for x in guards)
    assert all(x["windows"] == [cg.W.IO] for x in guards)
    assert all(x["operation"] == "io_read" and not x["targets"] for x in guards)
    assert all(hi - lo < 0x10000 - 1 for lo, hi in info["memory"].values())


def test_dedicated_page_requires_stack_opcode(prefix):
    top = parsed(
        prefix,
        """
    func.func @play(%index:i8,%buf:memref<65536xi8>)->i8 {
        %page=arith.constant 256:i16
        %x=arith.extui %index:i8 to i16
        %a=arith.ori %page,%x:i16
        %i=arith.index_castui %a:i16 to index
        %v=memref.load %buf[%i]:memref<65536xi8>
        return %v:i8
    }""",
    )
    fn = funcs_of(top)["play"]
    load = next(op for op in fn.walk() if op.name == "memref.load")
    obj = SimpleNamespace(name="stack", low=256, high=511)
    mod = SimpleNamespace(
        mem=SimpleNamespace(image=b"\x68\xbd"),
        storage={load: obj},
        opcodes={},
        copies_of=lambda _, pc: [pc],
    )
    stacks = inv._stacks  # pylint: disable=protected-access
    load.pc = 0
    assert stacks(mod, {fn: [(load, ())]}) == {"stack": {0}}
    load.pc = 1
    assert not stacks(mod, {fn: [(load, ())]})


def test_overlapping_pointer_and_data():
    access = AccessFacts(b"\xb1")
    slots = {(0, False, 0): {10}, (0, False, 1): {11}, (0, False, 2): {10, 12}}
    fn = SimpleNamespace(
        mod=SimpleNamespace(
            access=access,
            proof=SimpleNamespace(slots=slots),
            copy_ivs=lambda *_: [(0, (0, 65535))],
        )
    )
    load = SimpleNamespace(name="memref.load", prop=lambda _: None)
    slot = inv._slot  # pylint: disable=protected-access
    assert slot(fn, load, {11}) == "pointer_high"
    assert slot(fn, load, {12}) == "data"
    assert slot(fn, load, {10}) == "unknown"


def test_missing_emission_is_a_miss(prefix, monkeypatch):
    """A live table read needs both an allocation and a mapped C location."""
    original = inventory.report

    def drop_locations(mod, program, info, modules, sites):
        return original(mod, program, dict(info, source_maps={}), modules, sites)

    monkeypatch.setattr(inventory, "report", drop_locations)
    with inventory.collect():
        _, _, info = translated(prefix, WINDOW, {})[-1]
    report = info["inventory"]
    assert recovery(report)["unresolved_table_reads"] == 1
    assert report["semantic"]["tables"][0]["reason"] == "missing_output"


def test_reach_singleton():
    program = Program(
        [],
        [],
        b"",
        set(),
        [],
        reach={1: (10, 10, 8, 8), 2: (10, 12, 8, 8), 3: (10, 12, 8, 8)},
        addr_sets={(3, False): [(10, 13)]},
    )
    assert program.unbounded() == [(2, "no set")]


def test_compact_guard(prefix):
    body = """
    func.func private @trap(i16)
    memref.global @ram : memref<65536xi8>
    func.func @load(%x: i8) {
      %limit = arith.constant 165 : i8
      %base = arith.constant 256 : i16
      %test = arith.cmpi ugt, %x, %limit : i8
      cf.cond_br %test, ^fail, ^access
    ^fail:
      func.call @trap(%base) : (i16) -> ()
      return
    ^access:
      %ram = memref.get_global @ram : memref<65536xi8>
      %wide = arith.extui %x : i8 to i16
      %addr = arith.addi %wide, %base : i16
      %i = arith.index_castui %addr : i16 to index
      %v = memref.load %ram[%i] : memref<65536xi8>
      func.call @io_write(%base,%v) : (i16,i8) -> ()
      return
    }
    """
    fn = funcs_of(parsed(prefix, body))["load"]
    load = next(op for op in fn.walk() if op.name == "memref.load")
    test = next(op for op in fn.walk() if op.name == "arith.cmpi")
    limits = portable._table_limits
    assert dict(limits(fn, {load: portable.Storage("data", 256, 338, False)})) == {test: 82}
    assert not dict(limits(fn, {load: portable.Storage("data", 256, 511, False)}))


def test_dead_read_is_data_and_rmw_write_is_bus(prefix, tmp_path):
    source = """
    entry: LDA $C010
           LDA #1
           STA $C000,X
           INC $C011
           RTS
    end:
    """
    image, labels, loaded = cg.assemble(source)
    sensitive = tuple(range(0xC000, 0xC100))
    with inventory.collect():
        code, header, info = cg.translate(prefix, image, labels, loaded, sensitive=sensitive)
    cg.play(tmp_path, code, header, image, labels, cg.entry_calls([0, 255]), sensitive)
    roles = [(r["operation"], r["access_role"]) for r in info["inventory"]["io"]]
    assert roles == [
        ("io_read", "data"),
        ("io_read", "bus"),
        ("io_write", "data"),
        ("io_read", "data"),
        ("io_write", "bus"),
        ("io_write", "data"),
    ]
    assert "io_bus_write(" in code and "io_bus_read(" in code


def test_slot_direction_and_pointer_alias():
    access = AccessFacts(bytes([0xB1, 0xFF]))
    assert access.pointer(0) == (255, 0)
    assert [access.slot(0, i) for i in range(4)] == ["pointer-low", "pointer-high", "data", None]
    facts = SimpleNamespace(
        slots={(0, False, 0): {255}, (0, False, 1): {0}, (0, False, 2): {0, 1}},
        accesses={(0, False): {255, 0, 1}},
    )
    assert access.data(facts, 0, False) == {0, 1}
    mixed = AccessFacts(bytes([0xB1, 0xFF]), {0: [0xB1, 0xAD]})
    assert mixed.slot(0, 0) is None and mixed.data(facts, 0, False) == {255, 0, 1}
    partial = SimpleNamespace(slots={(0, False, 1): {0}}, accesses=facts.accesses)
    assert access.data(partial, 0, False) == {255, 0, 1}


def test_mixed_indirect_store_keeps_bus_read(prefix, tmp_path):
    image, labels, loaded = cg.assemble(POINTED)
    entries, states, name = started(image, labels, ("init", "play"), [0])
    facts = proof(image, labels, ("init", "play"), accs=[0])
    sensitive = (0xC011, 0xC013)
    with inventory.collect():
        code, _, info = cgen.translate(
            image,
            entries,
            [cg.W.IO],
            sensitive,
            translation=cgen.Translation(
                loaded=loaded, states=states, prologue=name, iterator=True, proof=facts
            ),
            output=cgen.Output(prefix=prefix, header="t.h"),
        )
    calls = [("init", 0)] + [("play", 0)] * 8
    assert cg.play(tmp_path, code, info["headers"], image, labels, calls, sensitive) == len(calls)
    assert any(
        row["access_role"] == "bus" and labels["put"] in row["pcs"]
        for row in info["inventory"]["io"]
    )


def test_record_evidence(prefix):
    body = """
    func.func private @output(%i:i8,%j:i8,%buf:memref<65536xi8>) {
      %one=arith.constant 1:i8
      %s=arith.shli %i,%one:i8
      %t=arith.shli %j,%one:i8
      %a=arith.extui %s:i8 to i16
      %b=arith.extui %t:i8 to i16
      %p=arith.constant 32:i16
      %q=arith.constant 33:i16
      %r=arith.addi %a,%p:i16
      %u=arith.addi %a,%q:i16
      %v=arith.addi %b,%q:i16
      %x=arith.index_castui %r:i16 to index
      %y=arith.index_castui %u:i16 to index
      %z=arith.index_castui %v:i16 to index
      %d=memref.load %buf[%x]:memref<65536xi8>
      %e=memref.load %buf[%y]:memref<65536xi8>
      %f=memref.load %buf[%z]:memref<65536xi8>
      %io=arith.constant -16368:i16
      func.call @io_write(%io,%d):(i16,i8)->()
      return
    }
    func.func @play(%buf:memref<65536xi8>) {
      %i=arith.constant 3:i8
      func.call @output(%i,%i,%buf):(i8,i8,memref<65536xi8>)->()
      return
    }
    """
    funcs = funcs_of(parsed(prefix, body))
    f = funcs["output"]
    first, second, other = loads = [op for op in f.walk() if op.name == "memref.load"]
    obj = portable.Storage("ram", 32, 39, True)
    mod = SimpleNamespace(storage=dict.fromkeys(loads, obj), group_state=("ram",), funcs=[f])
    sources = portable_records.destinations(mod, MODEL, lambda *_: [0xC010])
    assert sources[0][first] == {"test_mode"}
    sources[1][second].update(("test_data", "test_mode"))

    def recover(*ops, layout=None):
        return portable_records.recover(mod, {f: [(op, ()) for op in ops]}, sources, layout)

    assert not recover(first)[1]
    assert not recover(first, other)[1]
    labels, records = recover(*loads)
    assert labels["ram", 1] == "test_offset"
    assert records["ram"] == ("records_0020", ("test_mode", "test_offset"))
    given = Layout([Table(32, 4, "instrument", stride=2)])
    assert recover(*loads, layout=given)[1]["ram"][1] == ("instrument", "test_offset")
    assert given.views == {"instrument": 32}
    play = funcs["play"]
    call = next(op for op in play.walk() if op.name == "func.call")
    f.mod = SimpleNamespace(sites={"output": [(play, call)]})
    assert not list(portable._edge_addresses(f, first))
    direct = funcs_of(parsed(prefix, body.replace("extui %s", "extui %i")))["output"]
    direct.mod = f.mod
    load = next(op for op in direct.walk() if op.name == "memref.load")
    assert list(portable._edge_addresses(direct, load)) == [(35, 36)]


def test_switch_selector_bounds(prefix):
    body = """
    func.func @play(%x:i8,%ram:memref<65536xi8>)->i8 {
      %base=arith.constant 256:i16
      %w=arith.extui %x:i8 to i16
      %a=arith.addi %w,%base:i16
      %i=arith.index_castui %a:i16 to index
      %v=memref.load %ram[%i]:memref<65536xi8>
      cf.switch %x:i8, [default: ^end(%x:i8), 1: ^end(%v:i8), 255: ^end(%v:i8)]
    ^end(%r:i8):
      return %r:i8
    }
    """
    f = funcs_of(parsed(prefix, body))["play"]
    load = next(op for op in f.walk() if op.name == "memref.load")
    assert set(portable._edge_addresses(f, load)) == {(257, 258), (511, 512)}


@pytest.mark.parametrize(("other", "role"), [(4, "flags"), (12, "packed_bits"), (3, None)])
def test_bitfield_evidence(prefix, other, role):
    f = funcs_of(
        parsed(
            prefix,
            f"""
    func.func @play(%x:i8) -> (i8,i8) {{
        %a=arith.constant 1:i8
        %b=arith.constant {other}:i8
        %lo=arith.andi %x,%a:i8
        %hi=arith.andi %b,%x:i8
        return %lo,%hi:i8,i8
    }}
    """,
        )
    )["play"]
    assert portable_records._masked(f, f.blocks[0].args[0][0]) == role


def test_player_preserves_consumed_reads_without_bus_reads(prefix, tmp_path):
    image, labels, loaded = cg.assemble("""
    entry: LDA $C010
           STA $C000,X
           RTS
    end:
    """)
    with inventory.collect():
        code, header, info = cg.translate(prefix, image, labels, loaded)
    assert "io_bus_read(" not in code
    assert [(r["operation"], r["access_role"]) for r in info["inventory"]["io"]] == [
        ("io_read", "data"),
        ("io_write", "data"),
    ]
    cg.play(tmp_path, code, header, image, labels, cg.entry_calls([0, 255]), ())


def test_relocated_mirror():
    """A window onto a chip elsewhere is a bank of the chip's name, as its home is."""
    model = Model({}, mirrors=((0x2000, 0x2080, 32, 0xC000),), names=_named)
    program = SimpleNamespace(names=model.names, banks=inv.banks(model))
    register = inv._register  # pylint: disable=protected-access
    assert program.banks == ((32, 0xC000, "TEST"), (128, 0x2000, "TEST"))
    assert register(program, [], (0x2010, 0x2011)) == ("bank", "TEST")
    assert register(program, [], (0xC010, 0xC020)) == ("raw", None)

"""Instruction bindings and data-flow evidence for modified bytes."""

from test_certified import lifted, plays, translated
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from test_portable_inventory import MODEL
from deity_informant import cgen, devices, profiles
from deity_informant.cgen import inventory
from deity_informant.smc import structure
from deity_informant.cgen import portable_operands as operands
from deity_informant.cgen.access import AccessFacts
from deity_informant.cgen.layout import Table

MIX = """
init:   RTS
play:   LDA #$03
high:   ORA #$10
        STA $C010
        LDA play+1
        EOR #$07
        AND #$0F
        STA play+1
        LDA high+1
        EOR #$30
        AND #$F0
        STA high+1
        RTS
end:
"""


def test_output_contributions(prefix):
    p, labels = lifted(MIX, devices=MODEL)
    text, _, _ = cgen.render(p, "t.h", prefix)
    lo, hi = labels["play"] + 1, labels["high"] + 1
    assert f"test_mode_bits_{lo:04x}" in text
    assert f"test_mode_bits_{hi:04x}" in text
    named, _, _ = cgen.render(p, "t.h", prefix, layout=[Table(lo, 1, "volume")])
    assert "volume" in named and f"test_mode_bits_{lo:04x}" not in named


def test_fetch_only(prefix):
    source = """
init:   RTS
play:   LDA #$03
high:   ORA #$10
        STA $C010
        AND #$0F
        EOR #$07
        STA play+1
        EOR #$04
        ASL
        ASL
        ASL
        ASL
        STA high+1
        RTS
end:
"""
    p, labels = lifted(source, devices=MODEL)
    text, _, _ = cgen.render(p, "t.h", prefix)
    assert f"test_mode_low_bits_{labels['play']+1:04x}" in text
    assert f"test_mode_high_bits_{labels['high']+1:04x}" in text


def test_variant_bindings():
    facts = AccessFacts(bytes(65536), {65535: [0xA9, 0xAD], 3: [0xD0], 5: [0xB1], 7: [0x85]})
    uses = facts.bindings(facts.forms, set(range(9)) | {65535})
    assert uses[65535] == {("lda", "opcode")}
    assert uses[0] == {("lda", "immediate"), ("lda", "address_lo")}
    assert uses[1] == {("lda", "address_hi")}
    assert uses[4] == {("bne", "displacement")}
    assert uses[6] == {("lda", "pointer")}
    assert uses[8] == {("sta", "address")}
    assert operands._binding(uses[0]) == "lda_address_lo_or_lda_immediate"


def test_multiple_sinks():
    assert operands._label({("level", "addend"), ("pitch", "addend")}, (1,), {}) is None
    assert operands._label({("pitch", "addend")}, (1,), {}) == "pitch_addend"
    assert operands._label({("pitch", "word_hi")}, (1,), {}) == "pitch_word_hi"
    assert operands._label({("mix", "bits")}, (1, 2), {1: {1, 2}, 2: {64}}) == "mix_bits"
    assert operands._label({(None, "bits")}, (1,), {1: {1, 2}}) is None


PACKED = """
init:   RTS
play:   LDA routing
        ORA resonance
        STA $C010
        LDA routing
        EOR #$07
        AND #$0F
        STA routing
        LDA resonance
        EOR #$30
        AND #$F0
        STA resonance
        RTS
routing: .byte 3
resonance: .byte 16
end:
"""


def _register(addr):
    if addr == 0xC010:
        return devices.Named(
            "TEST_MODE", None, addr, fields=(("TEST_ROUTING", 15), ("TEST_RESONANCE", 240))
        )
    if addr == 0xC011:
        return devices.Named("OTHER", None, addr)
    return None


def test_ram_packed_fields(prefix, tmp_path):
    model = devices.Model({}, names=_register)
    with inventory.collect():
        labels, image, *units = translated(prefix, PACKED, {"devices": model})
    code, _, info = units[0]
    root = structure._parse(code)
    for layout in info["inventory"]["layouts"]:
        storage = layout["storage"]
        names = structure.scalar_global_names(root, storage)
        assert {storage[key]["address"]: name for key, name in names.items()} == {
            labels[field]: f"test_{field}_bits_{labels[field]:04x}"
            for field in ("routing", "resonance")
        }
    plays(tmp_path, image, labels, code, info, 6)
    p, labels = lifted(PACKED, devices=model)
    custom, _, _ = cgen.render(p, "t.h", prefix, layout=[Table(labels["routing"], 1, "track_mask")])
    assert "track_mask" in custom and "test_routing_bits_" not in custom


def test_ambiguous_fields(prefix):
    model = devices.Model({}, names=_register)
    for source in (
        PACKED.replace(".byte 3", ".byte 19"),
        PACKED.replace("STA $C010", "STA $C010\n        STA $C011"),
    ):
        p, _ = lifted(source, devices=model)
        text, _, _ = cgen.render(p, "t.h", prefix)
        assert "test_routing_bits_" not in text


def test_storage_graph():
    a, b, c, d = ((obj, 0) for obj in ("a", "b", "c", "d"))
    stores = {a: {(b, "source")}, b: {(a, "source"), (c, "source")}}
    assert operands._sources(stores, {c: "cursor"}, {})[a] == {("cursor", "source")}
    stores[b].add((d, "source"))
    known = {c: "cursor", d: "counter"}
    assert operands._label(operands._sources(stores, known, {})[a], (), {}) is None
    stores[b] = {(c, "addend")}
    assert operands._sources(stores, {}, {c: {("pitch", "source")}})[a] == {(None, "addend")}


def test_combined_roles():
    assert operands._label({("pitch", "addend"), ("pitch", "subtrahend")}, (), {}) == "pitch_delta"
    assert operands._label({("pitch", "addend"), ("pitch", "minuend")}, (), {}) == "pitch_base"
    assert operands._label({("pitch", "bits"), ("pitch", "mask_input")}, (), {}) == "pitch_input"
    assert operands._label({("pitch", "word_hi"), ("pitch", "word_lo")}, (), {}) is None


CURSOR = """
init:   RTS
play:   LDX phase
        LDA table,X
        STA $C010
        INX
        TXA
        AND #3
        STA phase
        BNE skip
        LDA preset
        STA phase
skip:   TXA
        AND #1
        STA preset
        RTS
phase:  .byte 0
preset: .byte 0
table:  .byte 1,2,3,4
end:
"""


def test_cursor_source_and_external_layout(prefix):
    program, labels = lifted(CURSOR, devices=MODEL)
    target, source = (labels[k] for k in ("phase", "preset"))
    code, _, _ = cgen.render(program, "t.h", prefix)
    assert f"cursor_{target:04x} = cursor_source_{source:04x};" in code
    custom, _, _ = cgen.render(program, "t.h", prefix, layout=[Table(target, 1, "track_position")])
    assert f"track_position = track_position_source_{source:04x};" in custom


def test_fixed_storage_and_user_override(prefix):
    source = """
init:   RTS
play:   LDA $01
        AND #$F8
        ORA #$06
        STA $01
        RTS
end:
"""
    model = profiles.builtin("c64").spaces["memory"].model
    program, _ = lifted(source, devices=model)
    text, _, _ = cgen.render(program, "t.h", prefix)
    assert "cpu_port_0001" in text
    custom, _, _ = cgen.render(program, "t.h", prefix, layout=[Table(1, 1, "bank_switch")])
    assert "bank_switch" in custom and "cpu_port_0001" not in custom


def test_redundant_writeback_preserves_operand_fetch(prefix):
    source = """
init:   RTS
play:   LDA #2
        STA $C000
        STA play+1
        RTS
end:
"""
    p, labels = lifted(source)
    addr = labels["play"] + 1
    assert p.proof.fetches[addr] == (2,)
    with inventory.collect():
        text, header, info = cgen.render(p, "t.h", prefix)
    (key,) = [k for k, a in info["state"]["vars"].items() if a == addr]
    assert f"const uint8_t {key} = 2;" in header
    assert info["inventory"]["operand_sinks"][addr] == ["io_data"]
    assert f"io_write(49152u, lda_immediate_{addr:04x});" in text

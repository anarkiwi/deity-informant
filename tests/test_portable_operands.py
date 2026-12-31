"""Instruction bindings and data-flow evidence for modified bytes."""

from test_certified import lifted
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from test_portable_inventory import MODEL
from deity_informant import cgen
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

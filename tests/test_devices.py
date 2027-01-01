"""deity_informant.devices over a synthetic machine's model (``synthdev``): what each kind
of register lowers to, and the lift's register sets from it."""

import pytest
from retrochipmap.reads import ALL, submasks

import wholeprog_progs as W
from synthdev import DISP, MODEL, TONE

from deity_informant import NATIVE, wholeprog
from deity_informant.devices import bitmap, lower


def test_lowered_registers():
    """The lowering gives each canonical register once, its mirrors as addresses, a derived
    register's sets per control value and a latch none."""
    regs, addrs = lower(MODEL, [(TONE, TONE + 0x100)])
    assert len(addrs) == 0x100 and len(regs) == 0x20
    by = {r[0]: r for r in regs}
    osc = by[TONE + 0x1B]
    assert osc[4] == TONE + 0x12 and osc[5] == 0xFE and len(osc[6]) == 128
    assert osc[6][0] == bitmap(ALL)
    assert osc[6][submasks(0xFE).index(0x28)] == bitmap({0})
    regs, _ = lower(MODEL, [(DISP + 0x20, DISP + 0x21)])
    assert regs == [(DISP + 0x20, 0x0F, 0xF0, 0, -1, 0, [])]


#: A latch written through a mirror and read, a probe of voice 3 under its test bit, and a
#: read of an address the model does not describe.
LIFTED = """
entry:  LDA #$05
        STA $C860
        LDA $C820
        TAX
        LDA #$28
        STA $C912
        LDA $C91B
        TAY
        LDA $CB00
        RTS
"""


def _held(prog, pc, r):
    return set(dict(prog.regs)[pc][r])


@pytest.mark.skipif(not NATIVE, reason="needs the native extension")
def test_lift_takes_device_reads_from_the_model():
    """The lift's register sets: a latch read gives the value written, the probe its set
    under the written control value; an undescribed address gives any byte either way."""
    img, lab = W.assemble(LIFTED, 0x1000)
    kw = {"entry_sp": 0xFD, "loaded": (0x1000, 0x1020)}
    vol = [(DISP, 0xCC00)]
    with_model = wholeprog.lift(img, [lab["entry"]], vol, devices=MODEL, **kw)
    without = wholeprog.lift(img, [lab["entry"]], vol, **kw)
    tax, tay, end = lab["entry"] + 8, lab["entry"] + 17, lab["entry"] + 21
    assert _held(with_model, tax + 1, 1) == {0xF5} and len(_held(without, tax + 1, 1)) == 256
    assert _held(with_model, tay + 1, 2) == {0}
    assert _held(with_model, end, 0) == _held(without, end, 0) == set(range(256))


#: A routine storing a zero-page table that wraps to the page's start, its index any byte and
#: its extent up to the next object read.
WRAPPED = """
entry:  LDA #$77
        STA $02
        LDX $CB00
        LDA $0106
        JSR put
        LDA $02
        STA $C820
        RTS
put:    LDA #$05
        STA $FD,X
        RTS
"""


@pytest.mark.skipif(not NATIVE, reason="needs the native extension")
def test_call_modifies_a_table_wrapping_the_zero_page():
    """A call whose store wraps from the end of the zero page to its start may modify every
    byte it reaches on both sides."""
    img, lab = W.assemble(WRAPPED, 0x1000)
    kw = {"entry_sp": 0xFD, "loaded": (0x1000, 0x1020)}
    prog = wholeprog.lift(img, [lab["entry"]], [(DISP, 0xCC00)], devices=MODEL, **kw)
    assert {0x05, 0x77} <= _held(prog, lab["entry"] + 15, 0)


#: A device latch read back at an index: the lift knows its value, no byte of the program.
LATCHED = """
entry:  LDA #$35
        STA $C801
        LDY #$00
        LDA $C801,Y
        TAX
        LDA tab,X
        STA $C820
        RTS
tab:    .byte 0
"""


@pytest.mark.skipif(not NATIVE, reason="needs the native extension")
def test_a_device_answer_is_no_constant_byte():
    """The bytes the program holds constant are its own, never a register whose answer the
    model gives a load's value from."""
    img, lab = W.assemble(LATCHED, 0x1000)
    kw = {"entry_sp": 0xFD, "loaded": (0x1000, 0x1100)}
    prog = wholeprog.lift(img, [lab["entry"]], [(DISP, 0xCC00)], devices=MODEL, **kw)
    assert _held(prog, lab["entry"] + 11, 1) == {0x35}
    assert not [a for a in prog.code if DISP <= a < 0xCC00]


@pytest.mark.skipif(not NATIVE, reason="needs the native extension")
@pytest.mark.parametrize(
    "regs, message",
    [
        ([], "names register 0xc91b, which is not described"),
        ([(TONE + 0x1B, 0, 0, 0, TONE + 0x12, 0x18, [bitmap([0])] * 2)], "has 2 sets"),
        ([(TONE + 0x1B, 0, 0, 0, -1, 0, [b""])], "a set is 32 bytes"),
    ],
)
def test_a_malformed_lowered_model_is_refused(monkeypatch, regs, message):
    """A described address without its register, sets that are not one per value of the control
    bits and a set of another size are errors, not reads out of range."""
    a = TONE + 0x1B
    monkeypatch.setattr(wholeprog, "lower", lambda _model, _volatile: (regs, [(a, a)]))
    img = bytearray(0x10000)
    img[0x1000:0x1007] = bytes([0xAD, a & 0xFF, a >> 8, 0x8D, 0x00, 0x20, 0x60])
    with pytest.raises(ValueError, match=message):
        wholeprog.lift(bytes(img), [0x1000], [(TONE, TONE + 0x100)], devices=MODEL)

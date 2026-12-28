"""deity_informant.devices over a synthetic machine's model (``synthdev``): what each kind
of register answers, recurs at and lowers to, and the lift's register sets from it."""

import pytest

import wholeprog_progs as W
from synthdev import DISP, MODEL, TIMER, TONE

from deity_informant import NATIVE, wholeprog
from deity_informant import devices as D


def test_kinds():
    """A latch reads its last write through its mask and mirrors, a write-only register and an
    undescribed address any byte, a counter recurs at every value, a status register's
    acknowledge makes it sensitive, a derived register follows its control register."""
    st = D.State(MODEL)
    assert st.read(DISP + 0x20) == frozenset(range(0xF0, 0x100))
    st.write(DISP + 0x60, 0x05, 0)
    assert st.read(DISP + 0x20) == {0xF5} and st.read(DISP + 0xE0) == {0xF5}
    assert st.read(TONE) == D.ALL and st.read(0xCB00) is None and st.recur(0xCB00) == []
    assert st.recur(DISP + 0x12) == [frozenset({v}) for v in range(256)]
    assert TIMER + 0x0D in MODEL.sensitive([(TIMER, TIMER + 0x100)])
    assert DISP + 0x20 not in MODEL.sensitive([(DISP, TONE)])
    st.write(TONE + 0x12, 0x41, 0)
    assert st.read(TONE + 0x1B) == {0, 0xFF}
    st.write(TONE + 0x12, 0x28, 0)
    assert st.read(TONE + 0x1B) == {0}


def test_wait_forgets_the_times_of_the_writes():
    """A wait of unknown length keeps the written values and drops when they were written."""
    st = D.State(MODEL)
    st.write(DISP + 0x60, 0x05, 3)
    assert st.since(DISP + 0x60, 9) is not None
    st.wait()
    assert st.since(DISP + 0x60, 9) is None and st.read(DISP + 0x20) == {0xF5}


def test_timer_flag_recurs_while_its_timer_runs():
    """The timer's flag recurs once it runs continuously with its interrupt masked off; a
    one-shot timer or an unknown mask claims nothing."""
    st = D.State(MODEL)
    st.write(TIMER + 0x0E, 0x01, 0)
    assert st.recur(TIMER + 0x0D) == []
    st.write(TIMER + 0x0D, 0x7F, 0)
    (flag,) = st.recur(TIMER + 0x0D)
    assert all(v & 1 for v in flag) and 0x81 in flag
    st.write(TIMER + 0x0D, 0x81, 0)
    assert st.recur(TIMER + 0x0D) == []
    st.write(TIMER + 0x0D, 0x01, 0)
    st.write(TIMER + 0x0E, 0x09, 0)
    assert st.recur(TIMER + 0x0D) == []


def test_raster_flag_recurs_below_the_last_line():
    """The display's raster flag recurs for a compare line every frame reaches, its interrupt
    off."""
    st = D.State(MODEL)
    for addr, v in ((DISP + 0x11, 0x1B), (DISP + 0x12, 0x30), (DISP + 0x1A, 0)):
        st.write(addr, v, 0)
    assert len(st.recur(DISP + 0x19)) == 1
    st.write(DISP + 0x11, 0x9B, 0)
    assert st.recur(DISP + 0x19) == []


def test_lowered_registers():
    """The lowering gives each canonical register once, its mirrors as addresses, a derived
    register's sets per control value and a latch none."""
    regs, addrs = MODEL.lower([(TONE, TONE + 0x100)])
    assert len(addrs) == 0x100 and len(regs) == 0x20
    by = {r[0]: r for r in regs}
    osc = by[TONE + 0x1B]
    assert osc[4] == TONE + 0x12 and osc[5] == 0xFE and len(osc[6]) == 128
    assert osc[6][0] == D.bitmap(D.ALL)
    assert osc[6][D.submasks(0xFE).index(0x28)] == D.bitmap({0})
    regs, _ = MODEL.lower([(DISP + 0x20, DISP + 0x21)])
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
        ([(TONE + 0x1B, 0, 0, 0, TONE + 0x12, 0x18, [D.bitmap([0])] * 2)], "has 2 sets"),
        ([(TONE + 0x1B, 0, 0, 0, -1, 0, [b""])], "a set is 32 bytes"),
    ],
)
def test_a_malformed_lowered_model_is_refused(regs, message):
    """A described address without its register, sets that are not one per value of the control
    bits and a set of another size are errors, not reads out of range."""

    class Lowered:
        def lower(self, _volatile):
            return regs, [(TONE + 0x1B, TONE + 0x1B)]

    a = TONE + 0x1B
    img = bytearray(0x10000)
    img[0x1000:0x1007] = bytes([0xAD, a & 0xFF, a >> 8, 0x8D, 0x00, 0x20, 0x60])
    with pytest.raises(ValueError, match=message):
        wholeprog.lift(bytes(img), [0x1000], [(TONE, TONE + 0x100)], devices=Lowered())


def test_submasks_in_byte_order():
    for mask in range(256):
        assert D.submasks(mask) == [v for v in range(256) if v & mask == v]


def test_counter_overlapping_bits():
    st = D.State(D.Model({1: D.counter(mask=3, live=6, ones=1)}))
    assert st.read(1) == {1, 3, 5, 7}
    assert st.recur(1) == [{1, 3}, {3}, {5, 7}, {7}]
    st.write(1, 2, 0)
    assert st.read(1) == {3, 7}
    assert st.recur(1) == [{3}, {3}, {7}, {7}]

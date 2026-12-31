"""Explicit device banks shadow selected mirrors while retaining independent state."""

import pytest

from synthdev import MODEL, TIMER, TONE
from deity_informant import NATIVE, wholeprog
from deity_informant.smc.asm import assemble
from deity_informant.devices import ALL, Model, Named, State, ValuePart, counter, derived, latch


def test_banks_and_mirrors():
    second, third = 0xDE00, TONE + 0x20
    model = MODEL.with_banks(TONE, 32, (second, third))
    assert model.extra_banks == ((TONE, 32, second), (TONE, 32, third))
    assert MODEL.with_banks(TONE, 32, ()) is MODEL and not MODEL.extra_banks
    extended = MODEL.with_banks(TONE, 32, [second]).with_banks(TONE, 32, [third])
    assert extended.names(third + 18) == model.names(third + 18)
    assert model.names(TONE + 11) == MODEL.names(TONE + 11)
    assert model.names(second + 11) == Named("TONE2_V_CTRL", 1, second + 4, 7)
    assert model.names(third + 18) == Named("TONE3_V_CTRL", 2, third + 4, 7)
    assert model.names(third + 24) == Named("TONE3_MODE_VOL", None, third + 24)
    assert model.names(third + 31) is None
    assert MODEL.canon(third) == TONE and model.canon(third) == third
    assert model.canon(third + 32) == TONE and model.names(third + 32) is None
    state = State(model)
    state.write(second + 18, 0x40, 3)
    state.write(third + 18, 0x28, 4)
    assert state.read(second + 27) == {0, 255} and state.read(third + 27) == {0}
    assert state.read(TONE + 27) == state.read(third + 32 + 27) == ALL
    regs, addresses = model.lower([(TONE, TIMER), (second, second + 32)])
    assert len(regs) == 96 and dict(addresses)[third + 32] == TONE
    rows = {r[0]: r for r in regs}
    for base in (second, third):
        assert rows[base + 27][4] == base + 18
        assert rows[base + 27][6] == rows[TONE + 27][6]


def test_control_referenced_through_a_mirror():
    def flag(state, _at):
        control = state.held(6)
        return {0, 1} if control is None else {control & 1}

    primary = Model({2: latch(), 3: derived(flag, 6, 1)}, mirrors=((2, 8, 2),))
    model = primary.with_banks(2, 2, [4, 6])
    state = State(model)
    state.write(2, 1, 0)
    state.write(4, 0, 1)
    assert state.read(3) == {1} and state.read(5) == {0}
    assert state.read(7) == {0, 1}
    assert [model.reg(a).ctrl for a in (3, 5, 7)] == [2, 4, 6]


def test_banked_status_and_recurrence():
    status, control = TIMER + 0x1D, TIMER + 0x1E
    model = MODEL.with_banks(TIMER, 16, [TIMER + 16])
    state = State(model)
    state.write(control, 1, 0)
    state.write(status, 0x7F, 1)
    assert state.held(status) == 0 and state.held(TIMER + 13) is None
    assert state.recur(status) and not state.recur(TIMER + 13)
    assert model.sensitive([(TIMER, TIMER + 32)]) == [TIMER + 13, status]


def test_bank_time_and_external_dependencies():
    def elapsed(state, at):
        moment = state.since(1, at)
        if moment is None:
            return ALL
        return {state.last(1)[0] + moment[0] + min(state.read(0)) + len(state.recur(2))}

    primary = Model({0: latch(), 1: latch(), 2: counter(live=1), 3: derived(elapsed)})
    model = primary.with_banks(1, 3, [4])
    assert model.names is None
    state = State(model)
    state.write(0, 7, 0)
    state.write(4, 20, 3)
    assert state.read(6, 5) == {31} and state.read(3, 5) == ALL


@pytest.mark.parametrize(
    "base,size,extras",
    [
        (TONE, 0, (0,)),
        (TONE + 32, 32, (0,)),
        (TONE, 32, (0xFFF0,)),
        (TONE, 32, (TONE + 16,)),
        (TONE, 32, (TIMER,)),
        (TONE, 32, (0, 16)),
    ],
)
def test_invalid_banks(base, size, extras):
    with pytest.raises(ValueError):
        MODEL.with_banks(base, size, extras)


@pytest.mark.skipif(not NATIVE, reason="needs the native extension")
def test_lift_distinguishes_banks():
    image, labels = assemble(
        """
entry:  LDA #$28
        STA $C912
        LDA #$40
        STA $C932
        LDA $C91B
        TAX
        LDA $C93B
        TAY
done:   RTS
""",
        0x1000,
    )
    program = wholeprog.lift(
        image,
        [labels["entry"]],
        [(TONE, TIMER)],
        devices=MODEL.with_banks(TONE, 32, [TONE + 32]),
        loaded=(labels["entry"], labels["done"] + 1),
        entry_sp=0xFD,
    )
    regs = dict(program.regs)[labels["done"]]
    assert set(regs[1]) == {0} and set(regs[2]) == {0, 255}


def test_banked_logical_register():
    name = Named("TONE_FIRST", None, 2, part=ValuePart("TONE_LEVEL", 12, 0, 255))
    model = Model({2: latch()}, names={2: name}.get).with_banks(2, 1, [4])
    assert model.names(2) == name
    assert model.names(4).part == ValuePart("TONE2_LEVEL", 12, 0, 255)

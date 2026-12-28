"""Checks of generated state transitions against the jennings native CPU."""

import pytest
from jennings.devices.mpu6502 import NativeMPU
from jennings.memory import NativeMemory

from deity_informant.smc.asm import assemble
from deity_informant.smc.playroutine import cases


def test_progression_and_seed():
    fixed = list(cases())
    assert all(set(a.features) < set(b.features) for a, b in zip(fixed, fixed[1:]))
    assert {"pointer", "helpers", "multi_result", "alias", "operand", "reverse"} <= set(
        fixed[-1].features
    )
    generated = list(cases(7, 8))
    assert len(generated) == len(fixed) + 8 == len({c.name for c in generated})
    assert generated == list(cases(7, 9))[:-1]
    other = list(cases(8, 8))
    assert generated[: len(fixed)] == other[: len(fixed)] == fixed
    assert [c.source for c in generated] != [c.source for c in other]
    with pytest.raises(ValueError, match="rounds"):
        list(cases(rounds=-1))


@pytest.mark.parametrize("case", list(cases(7, 8)), ids=lambda c: c.name)
def test_playroutine(case):
    image, labels = assemble(case.source)
    assert labels["init"] < labels["play"] < labels["end"]
    mem = NativeMemory(bytes(image))
    cpu = NativeMPU(memory=mem)
    writes = []
    mem.subscribe_to_write(range(0xD400, 0xD420), lambda a, v: writes.append((a, v)))
    cpu.run_to_rts(labels["init"], 0, 10000)
    assert not writes and mem[labels["tick"]] == 0
    features = case.features
    state = labels.get("state")
    bias = mem[state] if state else 0
    order = (2, 1, 0) if state else (0,)
    offsets = (14, 7, 0) if "reverse" in features else (0, 7, 14)
    tick = total = 0
    for turn in range(case.plays):
        writes.clear()
        cpu.run_to_rts(labels["play"], 0, 10000)
        if not turn:
            step = mem[labels["tick"]]
            assert step in (1, 3, 5, 7)
            register = (writes[0][0] - 0xD400) % 7
            assert register != 4
        tick = (tick + step) % 8
        total += tick
        assert mem[labels["tick"]] == tick
        if "operand" in features:
            assert mem[labels["mask"] + 1] == tick
        if "pointer" in features:
            assert mem[0xFB] + 256 * mem[0xFC] == state
        expected = []
        for voice in order:
            offset = offsets[voice] if "offsets" in features else 0
            value = tick
            if state:
                value = ((bias ^ voice) + total) % 256
                assert mem[state + voice] == value
            if "operand" in features:
                value ^= tick
            expected.append((0xD400 + register + offset, value))
        assert writes == expected

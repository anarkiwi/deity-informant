"""Explicit device banks shadow selected mirrors and keep registers of their own in the lift."""

import pytest

from synthdev import MODEL, TIMER, TONE
from deity_informant import NATIVE, wholeprog
from deity_informant.devices import lower
from deity_informant.smc.asm import assemble


def test_lowered_banks():
    """Each bank has its own rows, a derived register's control and sets its own bank's, and
    the mirrors no bank shadows stay the primary's."""
    second, third = 0xDE00, TONE + 0x20
    model = MODEL.with_banks(TONE, 32, (second, third))
    regs, addresses = lower(model, [(TONE, TIMER), (second, second + 32)])
    assert len(regs) == 96 and dict(addresses)[third + 32] == TONE
    rows = {r[0]: r for r in regs}
    for base in (second, third):
        assert rows[base + 27][4] == base + 18
        assert rows[base + 27][6] == rows[TONE + 27][6]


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

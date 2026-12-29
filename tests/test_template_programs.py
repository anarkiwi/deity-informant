"""Template discovery on certified synthetic play loops."""

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import patterns, planner, templates
from deity_informant.smc.asm import assemble
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import Case


def _updates(case):
    _, labels = assemble(case.source, case.origin)
    with planner.capture() as checkpoints:
        exercise(case)
    assert len(checkpoints) == 1
    return labels, checkpoints[0]["updates"]


def _cursors(steps, origin):
    code = ["init: RTS", "play:"]
    data = ["table: .byte 2,11,5,23,17,9,4,31"]
    for voice, step in enumerate(steps):
        pos = f"pos{voice}"
        code.extend([f"LDX {pos}", "LDA table,X", f"STA ${0xD400 + 7 * voice:04X}", "TXA"])
        code.extend(["CLC", f"ADC #{step}", "AND #7"] if step is not None else ["EOR #3"])
        code.append(f"STA {pos}")
        data.append(f"{pos}: .byte {voice}")
    source = "\n".join([*code, "RTS", *data, "end:"])
    return Case("cursors", source, (), 16, origin)


_COUPLED = Case(
    "coupled",
    """init: RTS
play: LDA accum
CLC
ADC rate
STA accum
STA $D402
LDA rate
CLC
ADC accum
STA rate
STA $D409
INC independent
LDA independent
STA $D410
RTS
accum: .byte 1
rate: .byte 3
independent: .byte 0
end:
""",
    (),
    16,
)


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize("steps,origin", [((1, None, 3), 0x1000), ((None, 3, 1), 0x3800)])
def test_cursor_family(steps, origin):
    labels, updates = _updates(_cursors(steps, origin))
    forms = patterns.recover(updates)
    cursors = set()
    for voice, step in enumerate(steps):
        address = labels[f"pos{voice}"]
        form = forms[address]
        if step is not None:
            assert form.kind == "cursor"
            assert form.operations == (("step", step, 8),)
            cursors.add(address)
        else:
            assert form.operations == (("toggle", 3),)
    families = templates.discover(updates)["families"]
    assert {tuple(f["members"]) for f in families} == {
        tuple(sorted(cursors)),
        (labels[f"pos{steps.index(None)}"],),
    }


@pytest.mark.usefixtures("prefix")
def test_coupled_component():
    labels, updates = _updates(_COUPLED)
    components = templates.discover(updates)["components"]
    assert {labels["accum"], labels["rate"]} in [set(c["members"]) for c in components]

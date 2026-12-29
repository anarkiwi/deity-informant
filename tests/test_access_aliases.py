"""Direct and indexed references to the same certified state bytes."""

import pytest

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.smc.asm import assemble
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import Case

_SHARED = """init: RTS
play: INC state+2
LDA state+2
STA $D400
LDX #3
loop: LDA state,X
CLC
ADC state+1,X
STA state+1,X
DEX
BPL loop
LDA state+2
STA $D407
RTS
state: .byte 1,3,5,7,11
end:
"""


@pytest.mark.usefixtures("prefix")
@pytest.mark.parametrize("origin", [0x1000, 0x3800])
def test_fixed_byte_in_overlapping_views(origin):
    _, labels = assemble(_SHARED, origin)
    report = exercise(Case("shared", _SHARED, (), 16, origin))
    storage = report["layouts"][0]["storage"]
    uses = report["region_uses"]
    assert len(uses) >= 2 and not any(use["raw"] for use in uses)
    assert len({use["name"] for use in uses}) == 1
    region = storage[uses[0]["region"]]
    target = labels["state"] + 2
    views = [storage[name] for name in region["views"]]
    assert sum(v["address"] <= target < v["address"] + v["bytes"] for v in views) == 2
    for use in uses:
        assert use["function"] == "play" and use["role"] == "accumulator"
        assert use["index"] is None and not use["indexed"]
        assert storage[use["region"]]["address"] + use["offset"] == target

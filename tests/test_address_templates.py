"""Lossless translation of certified address sets into affine templates."""

import json
from types import SimpleNamespace

from test_certified import lifted
from deity_informant.cgen import evidence
from deity_informant.cgen.access import AccessFacts
from deity_informant.cgen.address_templates import discover

FIELDS = """
entry:  LDY #2
loop:   LDX offsets,Y
left:   LDA $3000,X
        STA $C000
right:  LDA $3002,X
        STA $C001
        DEY
        BPL loop
        RTS
offsets: .byte 0,8,20
end:
"""


def test_sparse_fields_from_certified_code():
    program, labels = lifted(FIELDS, ("entry",))
    mod = SimpleNamespace(access=AccessFacts(program.image, program.opcodes), decided=None)
    facts = evidence.collect(program, mod)
    result = discover(facts)
    assert result == json.loads(json.dumps(result))
    assert not result["unresolved"] and not result["conflicts"]
    [pair] = result["pairs"]
    assert pair["offset"] == 2
    template = result["templates"][pair["template"]]
    assert template["stride"] == 4 and template["count"] == 6
    assert template["holes"] == [[1, 1], [3, 4]]
    for side, base in (("left", 0x3000), ("right", 0x3002)):
        field = template["fields"][pair[side]]
        assert field["base"] == base
        [index] = field["sites"]
        assert facts["sites"][index]["pc"] == labels[side]


def _site(addresses, *, targets=None, role="data", slot=0, write=False):
    return {
        "certified": addresses,
        "targets": addresses if targets is None else targets,
        "slot": slot,
        "role": role,
        "write": write,
    }


def test_complete_support_and_slot_identity_required():
    sites = [
        _site([16, 24, 28]),
        _site([28, 16, 24]),
        _site([17, 21, 29]),
        _site([18, 26, 30], write=True),
        _site([19, 27, 31], role="pointer_low"),
        _site([18, 26, 30], slot=2),
        _site([20, 28, 32]),
    ]
    result = discover({"sites": sites})
    assert not result["pairs"]
    assert result["templates"][0]["fields"] == [
        {"base": 16, "sites": [0, 1]},
        {"base": 20, "sites": [6]},
    ]


def test_joined_changes_do_not_fill_gaps_or_invent_strides():
    sites = [
        _site([1, 2, 5], targets=[2, 3, 5]),
        _site([], targets=[7]),
        _site([8], slot=None),
        _site([9]),
    ]
    result = discover({"sites": sites})
    assert result["unresolved"] == [1, 2]
    assert result["conflicts"] == [
        {"site": 0, "extra": [3], "missing": [1]},
        {"site": 1, "extra": [7], "missing": []},
    ]
    sparse, fixed = result["templates"]
    assert sparse["holes"] == [[2, 3]]
    assert fixed["stride"] is None and fixed["count"] == 1

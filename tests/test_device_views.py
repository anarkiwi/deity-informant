"""Typed byte offsets, full bank access and original bus effects."""

from types import SimpleNamespace

import pytest

import test_cgen as T
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen
from deity_informant.cgen import cnodes as cn, deviceviews as dv, harness, planner
from deity_informant.cgen.exprs import binary, lit, var
from deity_informant.devices import Model, Named, write_only

BASE = 0xC800


def _names(a):
    voice, field = divmod(a - BASE, 3)
    if 0 <= voice < 3:
        return Named(("SYN_LO", "SYN_HI", "SYN_GATE")[field], voice, BASE + field, 3)
    return None


MODEL = Model(
    {BASE + i: write_only() for i in range(16)}, mirrors=((BASE, BASE + 256, 16),), names=_names
)


def _choose(targets, *, observed=(), interval=(0, 65535), model=MODEL):
    mod = SimpleNamespace(
        banks=dv.banks(model),
        proof=True,
        copies_of=lambda *_: [42],
        own_accesses=lambda *_: observed,
    )
    fn = SimpleNamespace(mod=mod, name="play", addr_iv=lambda _: interval)
    return dv.choose(fn, SimpleNamespace(name="memref.store", pc=42), targets)


def test_bank_views():
    ctrl = _choose([BASE + 2, BASE + 5, BASE + 8])
    assert ctrl.name == "SYN_GATE_AT" and ctrl.address == BASE + 2
    assert _choose([BASE + 2], observed=[BASE + 3]).name == "SYN_REG"
    assert _choose([BASE + 2, BASE + 11]).name == "SYN_REG"
    assert _choose(None, interval=(BASE, BASE + 15)).name == "SYN_REG"
    assert _choose([BASE + 1, BASE + 17]).name == "SYN_BUS_REG"
    assert _choose([BASE - 1, BASE]) is None
    assert _choose(None) is None
    assert not dv.banks(None) and not dv.banks(Model({}))
    assert not dv.banks(Model({}, mirrors=MODEL.mirrors, names=lambda _: None))
    assert (
        _choose(
            [BASE + 1],
            model=Model({}, mirrors=MODEL.mirrors, names=lambda a: Named("ONE_CTRL", None, a)),
        ).name
        == "ONE_REG"
    )


def test_relative_address_retains_dynamic_dependency():
    model = MODEL.with_banks(BASE, 16, (BASE + 16,))
    field = _choose([BASE + 18, BASE + 21], model=model)
    assert field.name == "SYN2_GATE_AT"
    value = binary("+", lit(BASE + 2, 16), var("offset", 8), 16)
    got = dv.emit(field, {}, value)
    assert got.refs == {"offset"}
    assert cn.key(got.node) == cn.key(
        cn.call("SYN2_GATE_AT", cn.binop("-", cn.ident("offset"), cn.const(16, True)))
    )
    with pytest.raises(ValueError, match="inconsistent device view"):
        dv.emit(field, {field.name: None}, value)


def test_replay_packed_voices_and_register_scan(prefix, tmp_path):
    src = """
entry: LDX #6
loop: STA $C802,X
STA $C812,X
DEX
DEX
DEX
BPL loop
LDX #8
clear: STA $C800,X
DEX
BPL clear
STA $C820
RTS
end:
"""
    image, labels, loaded = T.assemble(src)
    volatile = [(BASE, BASE + 256)]
    entries = [(labels["entry"], "entry")]
    with planner.capture() as records:
        c, h, info = cgen.translate(
            image,
            entries,
            volatile,
            loaded=loaded,
            prefix=prefix,
            header="t.h",
            devices=MODEL.with_banks(BASE, 16, (BASE + 16,)),
        )
    assert "volatile uint8_t bytes[16]" in c
    assert "io_write(SYN_GATE_AT(" in c and "io_write(SYN2_GATE_AT(" in c
    assert "io_write(SYN_REG(" in c and "io_write(SYN_BUS_REG(" in c
    assert {site["form"] for site in info["inventory"]["io"]} == {"field", "bank"}
    assert records[0]["io"] == info["inventory"]["io"]
    calls = T.entry_calls([0, 1, 255])
    assert harness.replay(
        T.compiled(tmp_path, c, h), image, {"entry": labels["entry"]}, calls, volatile
    ) == len(calls)


def test_combined_units_share_bank_type(tmp_path):
    field = _choose([BASE + 2, BASE + 5])
    bank = _choose([BASE, BASE + 1])
    parts = ["#include <stdint.h>"]
    for form in (field, bank):
        parts.extend(dv.definitions([form]))
    parts.append("uint16_t access_both(void) { return SYN_GATE_AT(3) - SYN_REG(1); }")
    lib = T.compiled(tmp_path, "\n".join(parts), "")
    assert lib.access_both() == 4

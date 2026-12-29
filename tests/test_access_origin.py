"""SSA access identity at the boundary to C expression reduction."""

from types import SimpleNamespace

import pytest

from deity_informant.cgen import cfunc, cnodes as cn, mlir, updates
from deity_informant.cgen.access import AccessFacts


def _indirect(interval, data, region=None):
    access = AccessFacts(bytes([0xB1, 0xF0]))
    proof = SimpleNamespace(
        slots={(0, False, 0): {240}, (0, False, 1): {241}, (0, False, 2): data},
        accesses={(0, False): data | {240, 241}},
    )
    mod = SimpleNamespace(
        proof=proof,
        access=access,
        modes=access.modes,
        copy_ivs=lambda *_: [(0, interval)],
    )
    load = mlir.Op("memref.load", ["%v"], ["%m", "%a"], "", [])
    sink = mlir.Op("func.return", [], ["%v"], "", [])
    fn = SimpleNamespace(mod=mod, users={"%v": [sink]}, dropped=set(), sinks={})
    return cfunc._origin(fn, load, (0,), interval, region)


@pytest.mark.parametrize(
    "interval,expected,slot,role",
    [
        ((240, 240), {240}, "pointer_low", "pointer"),
        ((241, 241), {241}, "pointer_high", "pointer"),
        ((256, 512), {256, 512}, "data", "result"),
        ((240, 256), {240, 241, 256}, "unknown", "result"),
    ],
)
def test_indirect_slots(interval, expected, slot, role):
    origin = _indirect(interval, {256, 512, 513})
    assert (origin.targets, origin.slot, origin.role) == (expected, slot, role)


def test_overlapping_data_and_pointer_cannot_choose_a_slot():
    origin = _indirect((240, 240), {240})
    assert origin.targets == {240} and origin.slot == "unknown"


def test_compound_keeps_both_accesses():
    load = _indirect((256, 256), {256})
    store = mlir.Op("memref.store", [], ["%x", "%m", "%i"], "", [])
    mod = SimpleNamespace(
        copy_ivs=lambda *_: [(7, (256, 256)), (9, (257, 257))],
        own_accesses=lambda pc, write: {256, 257} if write else set(),
    )
    fn = SimpleNamespace(mod=mod, arg_src={}, defs={})
    write = cfunc._origin(fn, store, (7, None, 9), (256, 257))
    assert write.targets == {256, 257} and write.role == "parameter_store"
    read, place = (cn.index("R0", cn.ident("i")) for _ in range(2))
    for node, origin in ((read, load), (place, write)):
        at = cn.prov(node.name)
        at.origin, at.access = origin, (origin.pcs, origin.write)
    stmt = cn.assign(place, cn.binop("+", read, cn.const(1)))
    step = updates.Updates(set(), set(), set()).single(stmt)
    assert step.op == "++"
    at = cn.prov(step.expr.name)
    assert at.origin == write and at.companions == (load,)
    assert at.access == ((7, None, 9), True) and at.also == (((0,), False),)


def test_indirect_unattributed_slots_are_retained():
    access = AccessFacts(bytes([0xB1, 0xF0]))
    proof = SimpleNamespace(
        slots={(0, False, i): {v} for i, v in enumerate((240, 241, 256, 512))},
        accesses={(0, False): {240, 241, 256, 512, 768}},
    )
    mod = SimpleNamespace(proof=proof, access=access, modes=access.modes)
    assert list(cfunc._slots(mod, 0, False)) == [
        ("pointer_low", {240}),
        ("pointer_high", {241}),
        ("unknown", {256}),
        ("data", {512}),
        ("unknown", {768}),
    ]


def test_expression_marker_retains_helper_origins():
    base = cn.ident("R0")
    at = cn.prov(base)
    at.origin = _indirect((241, 241), {256})
    call = cn.call("data_at", cn.marked(base, 2), cn.const(241))
    cn.prov(call).halves = tuple(call.args.exprs[:1])
    marked = cn.marked(call, 3)
    (arg,) = marked.coord.halves
    assert arg.coord.origin == at.origin and arg.coord.rec == 2
    assert marked.coord.rec == 3 and cn.prov(call).rec is None


def test_region_disambiguates_slots_without_clipping_a_slot():
    data = {256, 512}
    low = _indirect((0, 65535), data, (240, 1))
    assert low.slot == "pointer_low" and low.targets == {240}
    access = _indirect((0, 65535), data, (256, 1))
    assert access.slot == "data" and access.targets == data

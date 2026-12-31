"""Recover live scalar roles only from certified data and control dependencies."""

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
from deity_informant_evidence import runfacts

import test_cgen as cg
from test_certified import plays, translated
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

from deity_informant.cgen import inventory, portable_preserved
from deity_informant.cgen.access import AccessFacts

PREDICATE = """
init:   RTS
play:   LDA flag
        LDA #$FF
        STA flag
check:  LDA flag
branch: BMI done
        STA $C000
done:   RTS
flag:   .byte 255
end:
"""
UNRELATED = PREDICATE.replace("BMI", "BCC")
CONSTANT = """
init:   RTS
play:   LDX flag
        STX flag
        LDA table,X
        STA $C000
        INC tick
        LDA tick
        STA $C001
        RTS
table:  .byte 8,4,2,1
flag:   .byte 1
tick:   .byte 0
end:
"""


def test_folded_branch(prefix, tmp_path):
    """The emitted store retains both its value and the original predicate's identity."""
    with inventory.collect():
        labels, image, *units = translated(prefix, PREDICATE, {})
    code, _, info = units[0]
    addr = labels["flag"]
    assert f"predicate_{addr:04x} = 255u;" in code
    for layout in info["inventory"]["layouts"]:
        (row,) = layout["storage"].values()
        assert row["role_addresses"]["predicate"] == [addr]
        assert {site[1] for site in row["sites"]} == {"read", "write"}
    plays(tmp_path, image, labels, code, info, 2)


def test_folded_index(prefix, tmp_path):
    """A constant selector keeps its field and its role in the containing struct."""
    with inventory.collect():
        labels, image, *units = translated(prefix, CONSTANT, {})
    code, _, info = units[0]
    addr = labels["flag"]
    for layout in info["inventory"]["layouts"]:
        storage = layout["storage"]
        (member,) = [r for r in storage.values() if r["address"] == addr]
        assert not member["functions"] and member["kind"] == "field"
        assert member["role_addresses"] == {"constant_state": [addr]}
        assert storage[member["backing"]]["role_addresses"]["constant_state"] == [addr]
        assert not layout["unclassified"]
    plays(tmp_path, image, labels, code, info, 2)


def _module(source):
    image, labels, _ = cg.assemble(source)
    proof = runfacts.certify([image], labels["play"], [cg.W.IO], calls=2)
    addr = labels["flag"]
    live = np.zeros(len(image), dtype=bool)
    live[proof.certificates[0]["own"]["live"]] = True
    mod = SimpleNamespace(
        proof=proof,
        paths=proof,
        access=AccessFacts(image),
        scalars={"field": addr},
        allocations={"field": (addr, addr)},
        starts=np.tile(np.frombuffer(image, dtype=np.uint8), (2, 1)),
        live=live,
        mem=SimpleNamespace(io=np.zeros_like(live)),
        instruction_cells=np.zeros_like(live),
    )
    return mod, labels


def test_exact_dependency():
    owners = {"field": {"play"}}
    mod, labels = _module(PREDICATE)
    addr, pc = labels["flag"], labels["branch"]
    assert portable_preserved.roles(mod, owners) == {addr: "predicate"}
    other, _ = _module(UNRELATED)
    assert not portable_preserved.roles(other, owners)
    mod.instruction_cells[pc] = True
    assert not portable_preserved.roles(mod, owners)
    op = mod.access.image[pc]
    mod.proof = replace(mod.proof, fetches={pc: (op, other.access.image[pc])})
    assert not portable_preserved.roles(mod, owners)
    mod.proof = replace(mod.proof, fetches={pc: (op,)})
    assert portable_preserved.roles(mod, owners) == {addr: "predicate"}
    mod.proof.accesses[labels["check"], False] = frozenset((addr, addr + 1))
    assert not portable_preserved.roles(mod, owners)


def test_absent_access_requires_preservation():
    mod, labels = _module(UNRELATED)
    addr = labels["flag"]
    assert portable_preserved.roles(mod, {}) == {addr: "constant_state"}
    assert not portable_preserved.roles(mod, {"field": {"play"}})
    mod.allocations["alias"] = addr - 1, addr
    assert not portable_preserved.roles(mod, {"alias": {"play"}})
    del mod.allocations["alias"]
    for mask in (mod.live, mod.mem.io, mod.instruction_cells):
        mask[addr] ^= True
        assert not portable_preserved.roles(mod, {})
        mask[addr] ^= True
    mod.paths = replace(mod.proof, cells={addr: (0, 255)})
    assert not portable_preserved.roles(mod, {})
    mod.paths = mod.proof
    mod.starts[1, addr] = 0
    assert not portable_preserved.roles(mod, {})
    mod.starts[1, addr] = 255
    mod.paths = mod.proof = replace(mod.proof, cells=None)
    assert not portable_preserved.roles(mod, {})
    mod.proof = None
    assert not portable_preserved.roles(mod, {})


def test_transient_write():
    """The same value at each return need not survive the entire call."""
    mod, labels = _module(UNRELATED.replace("LDA #$FF", "LDA #0\n STA flag\n LDA #$FF"))
    assert set(mod.proof.cells[labels["flag"]]) == {0, 255}
    assert not portable_preserved.roles(mod, {})

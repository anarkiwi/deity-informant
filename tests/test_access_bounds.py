from dataclasses import replace

import pytest

import test_certified as cert
from deity_informant import cgen
from deity_informant.cgen import access


@pytest.mark.parametrize("src", [cert.WRAP, cert.POINTED, cert.PATCHED])
def test_missing_certified_access(src):
    img, labels, loaded = cert.T.assemble(src)
    names = ("init", "play")
    entries, states, name = cert.started(img, labels, names, [0])
    proof = cert.proof(img, labels, names, accs=[0])
    pc = labels.get("rd") or next(pc for pc, _, i in proof.slots if i == 2)
    accesses = dict(proof.accesses)
    del accesses[pc, False]
    broken = replace(proof, accesses=accesses)
    args = img, entries, [cert.T.W.IO]
    opts = {"loaded": loaded, "states": states, "prologue": name, "proof": broken}
    with pytest.raises(ValueError, match=f"{pc:#06x}: missing certified read"):
        cgen.translate(*args, **opts)
    _, _, info = cgen.translate(*args, **opts, report_only=True)
    assert pc in dict(info["unbounded"])


def test_widening_requires_evidence():
    program, _ = cert.lifted(cert.POINTED)
    assert program.widening
    key = next(iter(program.addr_sets))
    check = access.check_bounds(
        access.AccessFacts(program.image), program.proof, {key: [(0, 65536)]}
    )
    pc, valid, reason = next(check)
    assert not valid and pc == key[0] and "uncertified" in reason


def test_missing_pointer_slot():
    program, _ = cert.lifted(cert.POINTED)
    slots = dict(program.proof.slots)
    pc = next(pc for pc, _, i in slots if i == 2)
    del slots[pc, False, 2]
    proof = replace(program.proof, slots=slots)
    problems = dict(access.missing_accesses(program.image, proof, program.opcodes))
    assert problems[pc] == "missing certified data read slot 2"


def test_synthetic_extension_has_a_reason():
    program, labels = cert.lifted(cert.WRAP)
    paths = program.proof
    key = (labels["rd"], False)
    runs = [(labels["tab"], labels["end"])]
    certified = replace(paths, accesses={**paths.accesses, key: frozenset()})
    checks = access.check_bounds(access.AccessFacts(program.image), paths, {key: runs}, certified)
    assert any(valid and "synthetic" in reason for _, valid, reason in checks)


def test_witnessed_load_in_a_dispatch_still_requires_addresses():
    program, labels = cert.lifted(cert.WRAP)
    pc = labels["rd"]
    proof = program.proof
    fetches = {**(proof.fetches or {}), pc: (program.image[pc], 0x9D)}
    accesses = dict(proof.accesses)
    del accesses[pc, False]
    broken = replace(proof, fetches=fetches, accesses=accesses)
    problems = list(access.missing_accesses(program.image, broken, program.opcodes))
    assert problems == [(pc, "missing certified read addresses (absx)")]

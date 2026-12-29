"""Machine evidence from real certified paths, synthetic runs and lifted copy rows."""

import json
from dataclasses import replace
from types import SimpleNamespace

from awhbitahl import runfacts, synth
from darc_cyty import because
from darc_cyty.cells import cells
from darc_cyty.because import cell_because

import test_cgen as T
import test_underlay as U
from test_certified import VOICES, WRAP, lifted
from deity_informant import cgen, underlay
from deity_informant.cgen import evidence
from deity_informant.cgen.access import AccessFacts

INDIRECT = """
entry:  LDA #$FB
        STA $FB
        LDA #0
        STA $FC
        LDY #0
read:   LDA ($FB),Y
        STA $C000
        RTS
end:
"""


def _module(p):
    return SimpleNamespace(access=AccessFacts(p.image, p.opcodes), decided=cells(p.extents))


def test_pointer_data_overlap_and_missing_slots():
    """Reading a pointer byte as data has two obligations at the same address."""
    p, labels = lifted(INDIRECT, ("entry",))
    mod = _module(p)
    got = evidence.collect(p, mod)
    assert got == json.loads(json.dumps(got)) == evidence.collect(p, mod)
    rows = [r for r in got["sites"] if r["pc"] == labels["read"]]
    assert [(r["slot"], r["role"], r["targets"]) for r in rows] == [
        (0, "pointer_low", [251]),
        (1, "pointer_high", [252]),
        (2, "data", [251]),
    ]
    assert rows[2]["origins"] == {"251": ["s0"]}
    assert rows[2]["bases"] == [[251, 0]]
    assert got["scopes"]["certified"]["certificates"][0]["scope"] == {"calls": None}
    facts = replace(p.proof, slots=None, state_slots=None, bases=None, state_bases=None)
    unplaced = evidence.collect(replace(p, proof=facts, paths=facts), mod)
    [row] = [r for r in unplaced["sites"] if r["pc"] == labels["read"]]
    assert row["slot"] is None and row["role"] == "unresolved"
    assert row["targets"] == [251, 252]


def test_bounded_proof_and_byte_explanation():
    """A layout explanation is a query of darc-cyty's original decisions."""
    img, labels, loaded = T.assemble(WRAP)
    pc, table = labels["play"], labels["tab"]
    facts = runfacts.certify([bytes(img)], pc, [T.W.IO], calls=2)
    p, _ = cgen.lift(img, [(pc, "play")], [T.W.IO], loaded=loaded, proof=facts)
    mod = _module(p)
    before = mod.decided.json()
    got = evidence.collect(p, mod, explain_addresses=[table])
    assert got["scopes"]["certified"]["certificates"][0]["scope"] == {"calls": 2}
    [row] = [r for r in got["sites"] if r["pc"] == labels["rd"]]
    assert row["certified"] == row["targets"] == [table, table + 1]
    assert not row["synthetic"]
    assert got["because"][str(table)] == because(p.extents, mod.decided, table)
    assert got["because"][str(table + 1)] == dict(
        cell_because(mod.decided, table + 1), kind=p.extents.kind(table + 1)
    )
    assert mod.decided.json() == before


def test_folded_copies_keep_excluded_synthetic_writes_separate():
    """The unrun copies' synthesized increments read real bytes, but cannot add stores."""
    img, labels, loaded = T.assemble(VOICES)
    pc = labels["entry"]
    facts = runfacts.certify([bytes(img)], pc, [T.W.IO])
    syn = synth.synth([bytes(img)], pc, [T.W.IO], facts, quiet=True)
    p, _ = cgen.lift(img, [(pc, "entry")], [T.W.IO], loaded=loaded, proof=facts, synthetic=syn)
    got = evidence.collect(p, _module(p))
    indexed = {(r["pc"], r["write"]): r for r in got["sites"]}
    assert indexed[labels["i0"], True]["certified"] == [0x20]
    for i in (1, 2):
        q = labels[f"i{i}"]
        load, store = indexed[q, False], indexed[q, True]
        assert load["targets"] == store["synthetic"] == [0x20 + i]
        assert not store["certified"] and not store["targets"]
        [origin] = store["copies"]
        assert origin["copy"] == i and origin["origin"] == labels["i0"]
        ids = store["origins"][str(0x20 + i)]
        assert ids and all(got["origins"][k]["origin"] == "synthetic" for k in ids)


def test_uncertified_program_has_no_run_evidence():
    img, labels, loaded = T.assemble(INDIRECT)
    p, _ = cgen.lift(img, [(labels["entry"], "entry")], [T.W.IO], loaded=loaded)
    got = evidence.collect(p, None)
    assert not got["sites"] and not got["because"]
    assert got["scopes"] == {"certified": None, "synthetic": None}
    assert evidence.explain(p, None, 0xFB) is None


def test_banked_pointer_slots_have_state_origins():
    img, labels, loaded = U.program(U.POINTER)
    pc = labels["play"]
    facts = underlay.certify([img], pc, [U.IO], U.PORT, (2,))
    under = underlay.Under(U.PORT, {pc: {U.IN}}, underlay.runs([img], pc, U.PORT, (2,)))
    p, _ = cgen.lift(img, [(pc, "play")], [U.IO], loaded=loaded, proof=facts, under=under)
    got = evidence.collect(p, _module(p))
    rows = [r for r in got["sites"] if r["pc"] == labels["step"]]
    assert [r["banks"] for r in rows] == [{str(U.OUT): [a]} for a in (0xFB, 0xFC)] + [
        {str(U.OUT): [0xC010, 0xC011]}
    ]
    for row in rows:
        assert row["origins"] == {str(a): ["s0"] for a in row["targets"]}

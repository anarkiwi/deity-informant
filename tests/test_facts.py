"""Run facts a caller gives the C generator (:mod:`deity_informant.cgen.facts`): checked
against the code they name, and refused where it contradicts them."""

import pickle

import pytest

import test_cgen as T
import test_certified as C
import startfacts
from deity_informant import cgen
from deity_informant.cgen.facts import Facts, check

#: An indexed read, a store to I/O, a fixed read and a branch.
PROG = """
entry:  LDA tab,X
        STA $C010
        LDA cur
        BNE done
        INX
done:   RTS
cur:    .byte 0
tab:    .byte 1,2,3,4
end:
"""
#: A store into the operand of the read after it.
SMC = """
entry:  LDA #$10
        STA patch+1
patch:  LDA $1234
        STA $C010
        RTS
end:
"""

#: A ``BIT abs`` opcode byte skipping the load after it, which the branch reaches.
SKIP = """
entry:  LDA cur
        BEQ ms1
        LDA #$01
        .byte $2C
ms1:    LDA #$41
        STA $C010
        RTS
cur:    .byte 0
end:
"""


def program(src=PROG):
    """``(image, labels, loaded, facts)`` of ``src`` and its facts from the producer."""
    img, labels, loaded = T.assemble(src)
    return img, labels, loaded, C.proof(img, labels, ("entry",))[0]


def with_(facts, accesses=None, executed=(), edges=()):
    """``facts`` with ``accesses`` set and ``executed``/``edges`` added."""
    return Facts(
        facts.accesses if accesses is None else {**facts.accesses, **accesses},
        facts.executed | frozenset(executed),
        facts.edges | frozenset(edges),
    )


def test_the_producers_facts_hold():
    """Facts of the machine's runs agree with the code: no error."""
    img, _, _, facts = program()
    check(facts, [img])


def test_an_access_that_never_runs_is_refused():
    """An access at an instruction outside the executed set."""
    img, labels, _, facts = program()
    bad = with_(facts, {(labels["done"] + 1, False): frozenset({0x10})})
    with pytest.raises(ValueError, match="never runs"):
        check(bad, [img])


def test_an_access_of_the_wrong_kind_is_refused():
    """A store claimed at a load."""
    img, labels, _, facts = program()
    bad = with_(facts, {(labels["entry"], True): frozenset({labels["tab"]})})
    with pytest.raises(ValueError, match=r"\(LDA\) does not store"):
        check(bad, [img])


@pytest.mark.parametrize(
    "site, off, ok",
    [("cur", 0, True), ("cur", 1, False), ("tab", 255, True), ("tab", 256, False)],
    ids=["fixed", "fixed-elsewhere", "indexed", "indexed-past"],
)
def test_an_address_its_mode_cannot_reach_is_refused(site, off, ok):
    """A fixed operand's access is the operand; an ``abs,X`` one lies within a byte past."""
    img, labels, _, facts = program()
    pc = labels["entry"] + (0 if site == "tab" else 6)
    bad = with_(facts, {(pc, False): frozenset({labels[site] + off})})
    if ok:
        check(bad, [img])
    else:
        with pytest.raises(ValueError, match="cannot access"):
            check(bad, [img])


def test_an_edge_its_instruction_cannot_take_is_refused():
    """A fixed read passes only to the next instruction; a branch to either arm."""
    img, labels, _, facts = program()
    lda, bne = labels["entry"] + 6, labels["entry"] + 9
    check(with_(facts, edges=[(bne, labels["done"]), (bne, bne + 2)]), [img])
    with pytest.raises(ValueError, match="cannot pass"):
        check(with_(facts, edges=[(lda, labels["done"])]), [img])


def test_overlapping_instructions_are_refused_unless_written_or_reached():
    """An executed pc inside another instruction is garbage, unless an entry stores into
    the bytes they share (self-modified code) or edges reach both (a skip)."""
    img, labels, _, facts = program()
    with pytest.raises(ValueError, match="overlap"):
        check(with_(facts, executed=[labels["entry"] + 1]), [img])
    img, labels, _, facts = program(SMC)
    inside = labels["patch"] + 1
    assert facts.accesses[(labels["entry"] + 2, True)] == frozenset({inside})
    check(with_(facts, executed=[inside]), [img])
    img, labels, _, facts = program(SKIP)
    on = program(SKIP.replace("cur:    .byte 0", "cur:    .byte 1"))[3]
    both = facts | on
    assert {labels["ms1"] - 1, labels["ms1"]} <= both.executed
    check(both, [img])
    edges = frozenset(e for e in both.edges if e[1] != labels["ms1"])
    with pytest.raises(ValueError, match="overlap"):
        check(Facts(both.accesses, both.executed, edges), [img])


def test_code_that_may_change_is_not_decoded():
    """A site whose bytes an entry stores, or that differ between the states, is taken as
    given."""
    img, labels, _, facts = program()
    pc = labels["entry"] + 6
    far = {(pc, False): frozenset({0x2000})}
    with pytest.raises(ValueError, match="cannot access"):
        check(with_(facts, far), [img])
    smc, slabels, _, sfacts = program(SMC)
    check(with_(sfacts, {(slabels["patch"], False): frozenset({0x2000})}), [smc])
    other = bytearray(img)
    other[pc + 1] ^= 0xFF
    check(with_(facts, far), [img, other])


def test_facts_must_match_the_start_states():
    """Facts of a different count of states than the lift starts from, or whose states'
    accesses are not the accesses, are refused; so is a code state without facts."""
    img, labels, loaded, facts = program()
    ents = [(labels["entry"], "entry")]
    two = Facts(facts.accesses, facts.executed, facts.edges, states=(facts.accesses,) * 2)
    with pytest.raises(ValueError, match="2 states for 1"):
        cgen.lift(img, ents, [T.W.IO], loaded=loaded, proof=two)
    short = Facts(facts.accesses, facts.executed, facts.edges, states=({},))
    with pytest.raises(ValueError, match="not the accesses"):
        cgen.lift(img, ents, [T.W.IO], loaded=loaded, proof=short)
    img2, labels2, loaded2 = T.assemble(T.CURSOR)
    ents2, states, name = T.starts(img2, labels2, ("init", "play"), 0)
    proof, _ = startfacts.proven(img2, [labels2["play"]], [T.W.IO], labels2["init"])
    kw = {"loaded": loaded2, "states": states, "prologue": name, "proof": proof}
    kw["code_states"] = [bytes(img2)]
    with pytest.raises(ValueError, match="code state 0 has no facts"):
        cgen.lift(img2, ents2, [T.W.IO], **kw)


def test_the_join_holds_each_sides_slots_bases_cells_and_scratch():
    """Joined facts hold both sides' slots, bases, cells and scratch, and each start state's
    own slots and bases joined state by state; one side's per-state facts alone are kept."""
    k, q = (0x1000, False, 0), (0x1003, True, 0)
    a = Facts(
        slots={k: frozenset({0x20})},
        bases={k: frozenset({(0x2000, 0)})},
        state_slots=({k: frozenset({0x20})},),
        state_bases=({k: frozenset({(0x2000, 0)})},),
        cells={0x20: (1,)},
        scratch=frozenset({0x30}),
    )
    b = Facts(
        slots={k: frozenset({0x21}), q: frozenset({0x40})},
        bases={k: frozenset({(0x2000, 1)})},
        state_slots=({k: frozenset({0x21})},),
        cells={0x20: (0, 1), 0x41: (7,)},
        scratch=frozenset({0x31}),
    )
    j = a | b
    assert j.slots == {k: frozenset({0x20, 0x21}), q: frozenset({0x40})}
    assert j.bases == {k: frozenset({(0x2000, 0), (0x2000, 1)})}
    assert j.state_slots == ({k: frozenset({0x20, 0x21})},)
    assert j.state_bases == a.state_bases
    assert j.cells == {0x20: (0, 1), 0x41: (7,)} and j.scratch == {0x30, 0x31}


def test_facts_an_older_version_pickled_load_with_the_fields_it_lacked_at_their_defaults():
    """Facts pickled with only some of today's fields (an older version's) load with the rest
    at their defaults and the ones they had kept, and join."""
    acc, ran = {(0x1000, False): frozenset({0x20})}, frozenset({0x1000})
    old = object.__new__(Facts)
    vars(old).update(accesses=acc, executed=ran)
    loaded = pickle.loads(pickle.dumps(old))
    assert (loaded.accesses, loaded.executed) == (acc, ran)
    assert (loaded.slots, loaded.bases, loaded.cells, loaded.proven) == ({}, {}, {}, {})
    assert (loaded.states, loaded.state_slots, loaded.scratch) == ((), (), frozenset())
    assert (loaded | Facts(executed=frozenset({0x1003}))).executed == ran | {0x1003}

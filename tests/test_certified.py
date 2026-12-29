"""Run facts (``docs/certified.md``): the entry certified and verified by the producer
(awhbitahl's ``runfacts.certify``) from each state init leaves, anything unproven refused, and
the C generator lifting with the facts it is given and the synthetic facts of its frontier."""

# pylint: disable=import-error,redefined-outer-name,unbalanced-tuple-unpacking,unnecessary-dunder-call,no-value-for-parameter

import functools
import re
import types

import numpy as np
import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from awhbitahl import facts as cfacts, provenance, runfacts, synth
from cloudchaymber import masks
from darc_cyty.cells import Cells
from pycparser import CParser
from deity_informant import cgen, wholeprog
from deity_informant.cgen import (
    cfunc,
    cnodes as cn,
    emit,
    header,
    mlir,
    printer,
    program,
    promotion,
    rendering,
    scratch,
)

pytestmark = T.pytestmark

#: The entry reads a counter-indexed table; the counter wraps at 4, so it repeats every 4 calls.
WRAP = """
init:   LDA #$00
        STA cur
        RTS
play:   LDX cur
rd:     LDA tab,X
        STA $C010
        INX
        CPX #$04
        BNE keep
        LDX #$00
keep:   STX cur
        RTS
cur:    .byte 0
tab:    .byte 1,2,3,4
end:
"""
#: The entry reads an I/O register: an input the certificate cannot cover.
VOLATILE = """
play:   LDA $C000
        STA $C010
        RTS
end:
"""
#: A 16-bit counter: its state repeats only after 65536 calls.
COUNTER = """
play:   INC lo
        BNE done
        INC hi
done:   RTS
lo:     .byte 0
hi:     .byte 0
end:
"""
#: The entry jams the processor.
JAM = """
play:   .byte $02
end:
"""


def started(img, labels, entries, accs=None):
    """``(entries, states, prologue)`` of ``entries``: init's run for each of ``accs``."""
    init = list(entries).index("init") if "init" in entries else None
    return T.starts(img, labels, entries, init, accs)


def proven(image, played, volatile, init=None, states=None):
    """The certified facts of the entry pcs ``played`` from each of ``states`` (else what
    ``init`` leaves, else ``image``), unioned over the entries."""
    if states is None and init is not None:
        states = provenance.starts(image, init, volatile)
    memories = [s.memory for s in states or ()] or [bytes(image)]
    return functools.reduce(
        cfacts.union, (runfacts.certify(memories, pc, volatile) for pc in played)
    )


def proof(img, labels, entries, **init):
    """The facts the producer certifies for the entries but init."""
    ents, states, _ = started(img, labels, entries, init.get("accs"))
    return proven(img, [pc for pc, _ in ents], [T.W.IO], states=states)


def lifted(src, entries=("init", "play"), **kw):
    """``(Program, labels)`` of ``src`` lifted with its run facts certified."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, entries, [0])
    facts = proof(img, labels, entries, accs=[0])
    kw.update(states=states, prologue=name, proof=facts)
    p, _ = cgen.lift(img, ents, [T.W.IO], loaded=loaded, **kw)
    return p, labels


def test_play_accesses_are_certified():
    """The entry's table read takes exactly the four bytes the wrapping counter reaches and every
    instruction of the entry is a fact; init, never translated, has none; each certificate
    verifies."""
    p, labels = lifted(WRAP)
    fx = p.proof
    tab = labels["tab"]
    assert fx.accesses[(labels["rd"], False)] == frozenset(range(tab, tab + 4))
    assert not any(pc < labels["play"] for pc, _ in fx.accesses)
    assert fx.proven == {labels["play"]: "certificate"}
    assert fx.ran(labels["keep"]) and not fx.ran(labels["init"])
    assert (labels["rd"], labels["rd"] + 3) in fx.edges
    assert fx.addresses([labels["rd"], labels["keep"]]) == set(range(tab, tab + 4)) | {
        labels["cur"]
    }
    summary = fx.summary()
    assert [c["ok"] for c in summary["certificates"]] == [True] * len(fx.certificates)
    assert summary["entries"][f"{labels['play']:04x}"] == "certificate"


def test_no_init_certifies_play_from_the_image():
    """Without init, the entry is certified from the image itself."""
    p, labels = lifted(COUNTER.replace("INC hi", "LDA #0\n        STA lo"), entries=("play",))
    assert p.proof.proven == {labels["play"]: "certificate"}


@pytest.mark.parametrize("src", [VOLATILE, JAM])
def test_unprovable_play_is_refused(src):
    """An entry reading an input or not returning has no certificate: the lift refuses it."""
    with pytest.raises(runfacts.Unproven):
        lifted(src, entries=("play",))


def test_a_counter_is_proven_on_the_bits_its_branches_need():
    """Only ``lo``'s Z flag reaches a branch: on the needed bits the state repeats, so the
    counter is exact by taint with ``lo`` given every value and ``hi`` open, no bit needed."""
    img, labels, _ = T.assemble(COUNTER)
    fx = runfacts.certify([bytes(img)], labels["play"], [T.W.IO])
    assert fx.proven == {labels["play"]: "certificate"}
    (c,) = fx.certificates
    assert (c["exact"]["claim"], c["exact"]["by"]) == ("exact", "taint")
    assert labels["lo"] in c["open"]["every value"]
    assert labels["hi"] in c["open"]["no bit needed"]


def test_translate_reports_its_facts(prefix):
    """``info["certified"]`` names how each entry is proven and what is assumed."""
    img, labels, loaded = T.assemble(WRAP)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    kw = {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix}
    _, _, info = cgen.translate(img, ents, [T.W.IO], (), proof=facts, **kw)
    assert info["certified"]["entries"] == {f"{labels['play']:04x}": "certificate"}
    assert info["certified"]["assumed"] == list(runfacts.ASSUMED)


#: The entry counting in a 16-bit counter only where ``on`` is set, which init clears: the states'
#: runs never count; a code state setting it counts on every call, never repeating.
GATED = """
init:   LDA #$00
        STA on
        RTS
play:   LDA on
        BEQ done
count:  INC lo
        BNE done
        INC hi
done:   RTS
on:     .byte 0
lo:     .byte 0
hi:     .byte 0
end:
"""


def synthesized(src, entries=("init", "play")):
    """``(image, entries, kw, synthetic)`` of ``src``: its translate arguments with the song
    set's certified facts, and the synthetic facts of play's frontier."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, entries, [0])
    facts = proof(img, labels, entries, accs=[0])
    syn = synth.synth(states, labels["play"], [T.W.IO], facts, quiet=True)
    kw = {"loaded": loaded, "states": states, "prologue": name, "proof": facts}
    return img, ents, kw, syn


def layout(h):
    """The lines of header ``h`` that lay out data: all but the trap sites and the constants
    of the code's tests, which follow the code."""
    return [
        line for line in h.splitlines() if not line.startswith(("#define CGEN_TRAPS", "#define K_"))
    ]


def test_unreachable_sides_fold_and_synthetic_facts_change_no_layout(prefix):
    """A side the synthetic facts find unreachable (play's count, gated by a byte only init
    stores) folds: no deopt, its arm lifted as the other; the extents, mirrors, song data and
    the header's layout are the song set's, byte for byte, with or without the synthetic
    facts."""
    img, ents, kw, syn = synthesized(GATED)
    sides = {(s.branch, s.target): s.outcome for s in syn.sides}
    assert "unreachable" in sides.values()
    plain = cgen.translate(img, ents, [T.W.IO], prefix=prefix, **kw)
    joined = cgen.translate(img, ents, [T.W.IO], prefix=prefix, synthetic=syn, **kw)
    assert not plain[2]["unreachable"]
    assert {(b, t) for b, t, _ in joined[2]["unreachable"]} == {
        k for k, v in sides.items() if v == "unreachable"
    }
    for key in ("song_data", "extents", "unmirrored", "certified"):
        assert plain[2].get(key) == joined[2].get(key)
    assert layout(plain[1]) == layout(joined[1]) and "trap(" not in T.body_of(joined[0], "play")
    assert "trap(" in T.body_of(plain[0], "play")
    seen = []

    def of_layout(lay):
        seen.append(lay)
        return syn

    called = cgen.translate(img, ents, [T.W.IO], prefix=prefix, synthetic=of_layout, **kw)
    assert called[:2] == joined[:2] and seen and seen[0] is not None
    assert [r[2]["lifts"] for r in (plain, joined, called)] == [2, 2, 2]
    assert "lift.synthetic" in called[2]["times"] and "lift.synthetic" not in joined[2]["times"]
    assert all(r[2]["times"]["lift.native"] <= r[2]["times"]["lift"] for r in (plain, called))
    assert called[2]["paths"] == joined[2]["paths"]
    edges = {tuple(e) for e in called[2]["paths"]["edges"]}
    assert {tuple(e) for e in plain[2]["paths"]["edges"]} <= edges


#: :data:`test_cgen.STRIDED_CALLED` with a load the lift bounds only by a whole byte of index,
#: over the records; called with ``A`` 0, it reads below them.
STRIDED_NEAR = T.STRIDED_CALLED.replace(
    "entry:  LDX #0", "entry:  TAY\n        LDA $2FF0,Y\n        STA $C010\n        LDX #0"
)


def strided_c(prefix, src, certified_):
    """The ``.c`` of ``src``'s entry, its facts certified or not."""
    img, labels, loaded = T.assemble(src)
    facts = proof(img, labels, ("entry",)) if certified_ else None
    c, _, _ = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        (),
        loaded=loaded,
        prefix=prefix,
        proof=facts,
    )
    return c


def test_the_facts_make_records_fields(prefix):
    """Records the lift promotes as fields reached by their number stay fields with the facts;
    records the lift without facts keeps as memory (a load it bounds by a whole byte reaches
    them) are fields with the facts, which show that load below them: the certified runs
    decide the records, the code's bound only checks them."""
    assert "store_data_field0[" in strided_c(prefix, T.STRIDED_CALLED, True)
    assert "V0_f01[" not in strided_c(prefix, STRIDED_NEAR, False)
    assert "store_data_field0[" in strided_c(prefix, STRIDED_NEAR, True)


#: Bytes no state reads, between the states' patterns.
FILLER = "\n".join("        .byte " + ",".join(["$EA"] * 20) for _ in range(15))
#: :data:`test_cgen.DATABLOCK` with two states: init points the entry's pattern base at the
#: state's own patterns, far apart; the entry reads each state's through a pointer from the data.
STATES_SRC = (
    T.DATABLOCK.replace(
        "init:   LDX #2",
        """init:   ASL A
        TAY
        LDA bases,Y
        STA base
        LDA bases+1,Y
        STA base+1
        LDX #2""",
    )
    .replace(
        "pats:   .byte 1,2,3,$FF",
        """bases:  .byte lo(pats),hi(pats),lo(pats2),hi(pats2)
pats:   .byte 1,2,3,$FF""",
    )
    .replace(
        "end:",
        "".join(
            [
                FILLER,
                """
pats2:  .byte 11,12,$FF
        .byte 13,14,15,$FF
        .byte 16,17,18,19,$FF
end:""",
            ]
        ),
    )
)


def test_states_hold_only_the_block_bytes_they_read(prefix, tmp_path):
    """Each state's header packs only the bytes of the data block its run reads, never the
    other state's patterns or the filler between, and places its reads there by the part
    search; the ``.c`` is one text, and every state replays from its own header."""
    img, labels, loaded = T.assemble(STATES_SRC)
    ents, states, name = started(img, labels, ("init", "play"), [0, 1])
    facts = proof(img, labels, ("init", "play"), accs=[0, 1])
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        loaded=loaded,
        states=states,
        prologue=name,
        prefix=prefix,
        proof=facts,
        header="t.h",
    )
    [whole] = [b["len"] for b in info["blocks"].values()]
    hs = info["headers"]
    lens = {a: int(re.search(r"#define B0_LEN (\d+)", h)[1]) for a, h in hs.items()}
    assert all(n < 300 < whole for n in lens.values())
    assert re.search(r"\bdata_at\(\s*O0_0,\s+", c) and not re.search(r"\bB\d+r\(|cgen_ix", c)
    plays(tmp_path, img, labels, c, info, 60)


#: A pointer init leaves per state into the state's data, read at two offsets, that the entry walks
#: forward and back every third call: the lift bounds it to the data block only, so a check
#: of its object folds into the block's reader, while every run stays inside the object.
WALK = """
init:   AND #$01
        ASL A
        TAX
        LDA tab,X
        STA $FB
        LDA tab+1,X
        STA $FC
        RTS
play:   LDY #$00
rd:     LDA ($FB),Y
        STA $C000
        INY
        LDA ($FB),Y
        STA $C001
        INC $FB
        DEC cnt
        BNE done
        LDA #$03
        STA cnt
        LDA $FB
        SEC
        SBC #$03
        STA $FB
done:   RTS
cnt:    .byte 3
tab:    .byte lo(d0),hi(d0),lo(d1),hi(d1)
d0:     .byte 1,2,3,4,5,6
d1:     .byte 7,8,9,10,11,12
end:
"""


def test_proven_reads_need_no_check(prefix, tmp_path):
    """Where the facts prove a pointer's reads stay inside the data block they are plain, with no
    bounds-checked reader; without them they go through it. Every state replays."""
    labels, img, (c0, _, plain), (c, _, info) = both(prefix, WALK)
    checked = re.compile(r"\b(?:rd|oob_rd|rdC\d+)\(")
    assert checked.search(T.body_of(c0, "play"))
    assert labels["rd"] in {pc for pc, _ in plain["unbounded"]}
    body = T.body_of(c, "play")
    assert not checked.search(body) and "trap(" not in body and not info["unbounded"]
    plays(tmp_path, img, labels, c, info, 12)


#: Three records of 7 bytes a routine is called with the offsets of: a byte only read, one
#: read and written beside it, and two a loop steps through one by one.
MIXED = """
entry:  LDX #20
clear:  LDA #1
        STA $3100,X
        DEX
        BPL clear
        LDX #0
        JSR rec
        LDX #7
        JSR rec
        LDX #14
rec:    LDA $3100,X
        CLC
        ADC $3101,X
        STA $3101,X
        ADC only,X
        ADC only+1,X
        STA only+1,X
        STA $C000,X
        RTS
only:   .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21
end:
"""


@pytest.mark.parametrize("mixed", [True, False])
def test_records_reached_mostly_by_offset_are_one_array(prefix, tmp_path, mixed):
    """A field whose records' offset a routine takes for more accesses of bytes than it has
    fields stays bytes, the routine taking the offset alone. With no more of them than fields
    it is a field, and the routine takes its number too. Nothing divides."""
    src = MIXED if mixed else MIXED.replace("LDA $3100,X", "LDA #1").replace("$3101,X", "$3141,X")
    img, labels, loaded = T.assemble(src)
    c, h, info = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
        header="t.h",
        proof=proof(img, labels, ("entry",)),
    )
    T.play(tmp_path, c, h, img, labels, T.entry_calls([0], 6))
    first = labels["only"] + 1
    assert (first in info["state"]["vars"].values()) != mixed and "/ 7" not in c
    assert ("f1(7);" if mixed else "f1(7, 1);") in c, c
    if mixed:
        assert any(a <= first and first + 14 < a + n for a, n in info["regions"])


def both(prefix, src, **opts):
    """``(labels, img, plain, proven)``: ``src``'s ``(c, h, info)`` translated from
    both start states without and with their run facts (and ``translate``'s ``opts``)."""
    return translated(prefix, src, {"proof": False, **opts}, opts)


def translated(prefix, src, *variants):
    """``(labels, img, *out)``: ``src``'s ``(c, h, info)`` translated from both start states
    once per ``variants``, each ``translate``'s options (a function of the labels), with the
    run facts but where its ``proof`` is False, and play's synthetic facts where its
    ``synthetic`` is True."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, ("init", "play"), [0, 1])
    facts = proof(img, labels, ("init", "play"), accs=[0, 1])
    kw = {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix}
    out = []
    for v in variants:
        v = v(labels) if callable(v) else v
        v = {**v, "proof": None if v.get("proof") is False else facts}
        if v.get("synthetic") is True:
            v["synthetic"] = synth.synth(states, labels["play"], [T.W.IO], facts, quiet=True)
        out.append(cgen.translate(img, ents, [T.W.IO], (), header="t.h", **kw, **v))
    return labels, img, *out


def plays(tmp_path, img, labels, c, info, n, accs=(0, 1)):  # pylint: disable=too-many-arguments
    """The entry ``c`` from each state's header, by ``init``'s argument: init, then ``n`` calls."""
    for a in accs:
        calls = [("init", a)] + [("play", 0)] * n
        T.play(tmp_path / str(a), c, info["headers"], img, labels, calls)


#: The entry reads a command from the state's data and, on a command no state holds, stores
#: through an index from the data into a buffer below the code: a store the lift checks
#: that no run makes.
UNRUN = """
buf:    .byte 0,0,0,0
init:   AND #$01
        ASL A
        TAX
        LDA tab,X
        STA $FB
        LDA tab+1,X
        STA $FC
        RTS
play:   LDY #$00
        LDA ($FB),Y
        CMP #$FF
br:     BNE skip
cut:    INY
        LDA ($FB),Y
        TAX
        LDA #$60
        STA buf,X
skip:   STA $C000
        RTS
tab:    .byte lo(d0),hi(d0),lo(d1),hi(d1)
d0:     .byte 1,2
d1:     .byte 3,4
end:
"""
#: The entry's branch only ever falls through; its target runs all the same.
ARM = """
init:   AND #$01
        ASL A
        TAX
        LDA tab,X
        STA $FB
        LDA tab+1,X
        STA $FC
        RTS
play:   LDY #$00
        LDA ($FB),Y
        CMP #$FF
br:     BEQ join
        STA $C001
join:   STA $C000
        RTS
tab:    .byte lo(d0),hi(d0),lo(d1),hi(d1)
d0:     .byte 1,2
d1:     .byte 3,4
end:
"""


def unrun_traps(info):
    """``[(pc, from)]`` of the ``unrun`` traps of ``info``."""
    return [(t["pc"], t["from"]) for t in info["trap_info"].values() if t["kind"] == "unrun"]


@pytest.mark.parametrize(
    "source, kept, cut",
    [
        (UNRUN, lambda body: "= 0x60;" in body, "cut"),
        (ARM, lambda body: "trap(" not in body, "join"),
    ],
    ids=["store-no-run-makes", "branch-arm-no-run-takes"],
)
def test_code_no_run_reaches_is_a_deopt(prefix, tmp_path, source, kept, cut):
    """Without the facts the store no run makes and the branch arm no run takes are lifted;
    with them each is a deopt where the untaken arm of the branch leads, the union of the
    song set's runs being the code. Both states replay."""
    labels, img, (c0, _, plain), (c, _, info) = both(prefix, source)
    assert kept(T.body_of(c0, "play")) and not unrun_traps(plain)
    assert not kept(T.body_of(c, "play")) and unrun_traps(info) == [(labels[cut], labels["br"])]
    plays(tmp_path, img, labels, c, info, 4)


def voice(k):
    """Voice ``k`` of :data:`VOICES`: counts its byte only where its flag is set."""
    return f"""v{k}:     LDA f{k}
        BEQ n{k}
i{k}:     INC $2{k}
n{k}:     LDA $2{k}
        STA $C00{k}
"""


#: Three copies of one voice; only the first voice's flag is set, so only its count runs.
VOICES = (
    "entry:\n"
    + "".join(voice(k) for k in range(3))
    + "        RTS\nf0:     .byte 1\nf1:     .byte 0\nf2:     .byte 0\nend:\n"
)


def test_synthetic_facts_close_sides_and_a_class_proves_its_copies_stores(prefix):
    """The song set's facts give the copies the shapes their own runs take, so they do not
    fold and each copy's untaken arm is a deopt. The synthetic facts close every voice's skip
    (its flag is song data); the other voices' counts store bytes no song stores (unproven),
    but the copies fold as one class, whose count the first voice's runs prove: no deopt."""
    img, labels, loaded = T.assemble(VOICES)
    facts = proof(img, labels, ("entry",))
    syn = synth.synth([bytes(img)], labels["entry"], [T.W.IO], facts, quiet=True)
    outcome = {s.branch: s.outcome for s in syn.sides}
    assert outcome == {labels[f"i{k}"] - 2: "closed" for k in range(3)}
    assert set(synth.unproven(facts, syn)) == {labels[f"i{k}"] for k in (1, 2)}
    ents = [(labels["entry"], "entry")]
    out = [
        cgen.translate(img, ents, [T.W.IO], (), loaded=loaded, prefix=prefix, **kw)
        for kw in ({"proof": facts}, {"proof": facts, "synthetic": syn})
    ]
    (_, _, cut), (_, _, info) = out
    assert (cut["stats"]["instances"], cut["stats"]["instance_copies"]) == (0, 0)
    opened = [(labels[f"i{k}"], labels[f"i{k}"] - 2) for k in (1, 2)]
    assert unrun_traps(cut) == [(labels["n0"], labels["i0"] - 2)] + opened
    assert (info["stats"]["instances"], info["stats"]["instance_copies"]) == (1, 3)
    assert not unrun_traps(info)


#: Play stores a command into its own operand, but only for a command the song never holds.
OPERAND = """
play:   LDA cmd
br:     BEQ op
st:     STA op+1
op:     LDA #$05
        STA $C010
        RTS
cmd:    .byte 0
end:
"""


def test_a_store_only_synthetic_runs_make_is_unrun(prefix):
    """The synthetic facts close the command's side, its store into the operand unproven:
    the joined facts keep the store's instruction among the code's paths, but it is lowered
    as unrun, a deopt where the side leads, and the operand stays the song's constant."""
    img, labels, loaded = T.assemble(OPERAND)
    facts = proof(img, labels, ("play",))
    syn = synth.synth([bytes(img)], labels["play"], [T.W.IO], facts, quiet=True)
    assert {s.branch: s.outcome for s in syn.sides} == {labels["br"]: "closed"}
    assert synth.unproven(facts, syn) == {labels["st"]: frozenset({labels["op"] + 1})}
    ents = [(labels["play"], "play")]
    plain, joined = (
        cgen.translate(img, ents, [T.W.IO], (), loaded=loaded, prefix=prefix, proof=facts, **kw)
        for kw in ({}, {"synthetic": syn})
    )
    assert labels["st"] in joined[2]["paths"]["executed"]
    assert unrun_traps(joined[2]) == unrun_traps(plain[2]) == [(labels["st"], labels["br"])]
    assert joined[:2] == plain[:2]
    assert (plain[2]["lifts"], joined[2]["lifts"]) == (2, 2)


def counter(k):
    """Copy ``k`` of :data:`COUNTERS`: on its flag, a count stored into its own operand."""
    return (
        f"v{k}:     LDA f{k}\nb{k}:     BEQ o{k}\ni{k}:     INC o{k}+1\n"
        f"o{k}:     LDA #$00\n        STA $C00{k}\n"
    )


#: Three copies of a self-modifying count, each covered differently: the first copy's flag is
#: set, so the song set runs its count; the second's is song data, which a synthetic state
#: varies; the third's is init's, clear in every state it leaves, so its count is unreachable.
#: (A side synth leaves open needs a refusal no copy of identical code meets: none here.)
COUNTERS = (
    "init:   STA f2\n        RTS\nplay:\n"
    + "".join(counter(k) for k in range(3))
    + "        RTS\nf0:     .byte 1\nf1:     .byte 0\nf2:     .byte 0\nend:\n"
)


def stepped(k):
    """Copy ``k`` of :data:`CLEARED`: a :func:`counter` and a sum kept in a cell of its own."""
    return counter(k) + (
        f"        LDA w{k}\n        STA $C01{k}\n        CLC\n        ADC #$01\n        STA w{k}\n"
    )


#: Copies of a self-modifying count whose operands init clears: the first copy's flag is set, the
#: others' are song data.
CLEARED = (
    "init:   LDA #$00\n"
    + "".join(f"        STA o{k}+1\n        STA w{k}\n" for k in range(3))
    + "        RTS\nplay:\n"
    + "".join(stepped(k) for k in range(3))
    + "        RTS\nf0:     .byte 1\nf1:     .byte 0\nf2:     .byte 0\n"
    + "".join(f"w{k}:     .byte 0\n" for k in range(3))
    + "end:\n"
)


def test_a_class_proves_the_only_stores_into_its_copies_operands(prefix):
    """No certified run patches the other copies' operands, and their unproven counts do: the
    copies fold as one class, whose count the first copy's runs prove."""
    _, _, (_, _, apart), (_, _, info) = translated(prefix, CLEARED, {}, {"synthetic": True})
    assert apart["stats"]["instances"] == 0 and unrun_traps(apart)
    assert (info["stats"]["instances"], info["stats"]["instance_copies"]) == (1, 3)
    assert not unrun_traps(info)


def test_copies_differently_covered_keep_their_cells(prefix, tmp_path):
    """The song set decides the first copy's operand a scalar cell; the synthetic facts close
    the second copy's count (its store unproven) and the third's is unreachable. A scalar is
    a field of its own, so the copies do not fold across it: the second copy's count is an
    unrun deopt, the third's side folds to its other arm, and the C replays."""
    img, labels, loaded = T.assemble(COUNTERS)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    syn = synth.synth(states, labels["play"], [T.W.IO], facts, quiet=True)
    sides = {(s.branch, s.target): s.outcome for s in syn.sides}
    assert sides == {
        (labels["b0"], labels["o0"]): "closed",
        (labels["b1"], labels["i1"]): "closed",
        (labels["b2"], labels["i2"]): "unreachable",
    }
    assert synth.unproven(facts, syn) == {labels["i1"]: frozenset({labels["o1"] + 1})}
    kw = {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix, "proof": facts}
    c, _, info = cgen.translate(img, ents, [T.W.IO], (), header="t.h", synthetic=syn, **kw)
    assert (info["stats"]["instances"], info["stats"]["instance_copies"]) == (0, 0)
    assert unrun_traps(info) == [(labels["i1"], labels["b1"])]
    assert [(b, t) for b, t, _ in info["unreachable"]] == [(labels["b2"], labels["i2"])]
    calls = [("init", 0)] + [("play", 0)] * 3
    T.play(tmp_path, c, info["headers"], img, labels, calls)


def exits(k):
    """Copy ``k`` of :data:`EXITS` and its exit: the flag's set arm leaves by a store of its
    own, then runs into the next copy."""
    store, to = ("STX", "STY", "STA")[k], "done" if k == 2 else f"v{k + 1}"
    copy = f"v{k}:     LDA f{k}\nb{k}:     BNE x{k}\n        STA $C00{k}\n        JMP {to}\n"
    return copy, f"x{k}:     {store} $C01{k}\n        JMP {to}\n"


#: Three copies whose flag's set arm leaves each by a store of its own; init sets the other
#: copies' flags from the state, and the first copy's is clear in every run, so only the
#: other copies leave there.
EXITS = (
    "init:   AND #$01\n        STA f1\n        STA f2\n        RTS\nplay:\n"
    + "".join(exits(k)[0] for k in range(3))
    + "done:   RTS\n"
    + "".join(exits(k)[1] for k in range(3))
    + "f0:     .byte 0\nf1:     .byte 0\nf2:     .byte 0\nend:\n"
)


def test_an_exit_some_copy_takes_is_the_classs(prefix, tmp_path):
    """Copies folded into one function leave by an exit to each copy's own code: where the
    first copy's target never ran but the others' did, the exit is still the class's and
    the copies fold; the continuation no run takes is a deopt, the others' are lifted."""
    labels, img, _, (c, _, info) = both(prefix, EXITS)
    assert (info["stats"]["instances"], info["stats"]["instance_copies"]) == (1, 3)
    assert [pc for pc, _ in unrun_traps(info)] == [labels["x0"]]
    assert "0xC010" not in c and "0xC011" in c and "0xC012" in c
    plays(tmp_path, img, labels, c, info, 3)


#: The entry reads a table through a counter that wraps at 3, inside a region a second read past
#: it also reaches: the table is a view into a region longer than what its read takes.
VIEW = """
play:   LDX cnt
        LDA tab,X
        STA $C000
        INX
        CPX #$03
        BNE keep
        LDX #$00
keep:   STX cnt
        LDY tab+20
        LDA tab,Y
        STA $C001
        RTS
cnt:    .byte 0
tab:    .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,5
        .byte 0,0,0,0,0,0,0,0,0,0
end:
"""


def test_a_tables_length_is_what_its_reads_take(prefix):
    """With the facts, a table that is a view into a longer region is as long as its sites'
    reads in the state's run take, not to the region's end."""
    img, labels, loaded = T.assemble(VIEW)
    facts = proof(img, labels, ("play",))
    ents = [(labels["play"], "play")]
    _, h, _ = cgen.translate(img, ents, [T.W.IO], (), loaded=loaded, prefix=prefix, proof=facts)
    defs = dict(re.findall(r"#define (\w+) (\S+)", h))
    assert int(defs["table0_ORG"], 16) == int(defs["R0_ORG"], 16) == labels["tab"]
    assert int(defs["table0_LEN"]) == 3 <= int(defs["R0_LEN"])


#: The entry reads one byte of each pattern through tables beside them, a data run past the code.
ONERUN = """
init:   LDA #0
        STA cnt
        RTS
pad:    .byte 7,7,7,7
cnt:    .byte 0
play:   LDX cnt
        LDA plo,X
        STA $FB
        LDA phi,X
        STA $FC
        LDY #0
rd:     LDA ($FB),Y
        STA $C000
        INX
        CPX #3
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
plo:    .byte lo(p0),lo(p1),lo(p2)
phi:    .byte hi(p0),hi(p1),hi(p2)
p0:     .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29
p1:     .byte 30
p2:     .byte 31
end:
"""


def test_a_read_kept_to_one_run_of_the_block_packs_per_state(prefix, tmp_path):
    """With the facts, a pointer whose bytes come from tables in one run of the data block
    (``pad``, before the code, is another) reads that run alone: the run is a block the
    header packs to the bytes the state reads, its read site's own object."""
    img, labels, loaded = T.assemble(ONERUN)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        loaded=loaded,
        states=states,
        prologue=name,
        prefix=prefix,
        proof=facts,
        header="t.h",
    )
    assert not re.search(r"\bB\d+r\(|cgen_ix", c)
    assert "data_at(O0_0, " in T.body_of(c, "play")
    T.play(tmp_path, c, info["headers"], img, labels, [("init", 0)] + [("play", 0)] * 12)


#: :data:`ONERUN` reading nearly every byte of its run: a byte left out between its patterns.
NEARLY = ONERUN.replace(
    "p0:     .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29",
    "p0:     .byte 1,0",
).replace("p1:     .byte 30", "p1:     .byte 30,0")


def test_a_block_of_one_run_packs_whatever_it_saves(prefix, tmp_path):
    """With the facts, a run of the data block whose states read all but a few of its bytes,
    in several segments, is still a block of its read site's object: what packing saves is
    song data, and the code reads it the same way whatever it saves."""
    img, labels, loaded = T.assemble(NEARLY)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        loaded=loaded,
        states=states,
        prologue=name,
        prefix=prefix,
        proof=facts,
        header="t.h",
    )
    assert info["blocks"] and "data_at(O0_0, " in c and not re.search(r"\bB\d+r\(", c)
    T.play(tmp_path, c, info["headers"], img, labels, [("init", 0)] + [("play", 0)] * 12)


#: Each state reads its own tables and patterns, one span of the run past the code.
SPANS = """
init:   STA sg
        LDA #0
        STA cnt
        RTS
cnt:    .byte 0
sg:     .byte 0
play:   LDX cnt
        LDA sg
        BNE s1
        LDA plo0,X
        STA $FB
        LDA phi0,X
        STA $FC
        JMP go
s1:     LDA plo1,X
        STA $FB
        LDA phi1,X
        STA $FC
go:     LDY #0
rd:     LDA ($FB),Y
        STA $C000
        INX
        CPX #5
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
plo0:   .byte lo(p0),lo(p0+1),lo(p0+2),lo(p0+3),lo(p0+4)
phi0:   .byte hi(p0),hi(p0+1),hi(p0+2),hi(p0+3),hi(p0+4)
p0:     .byte 1,2,3,4,5
plo1:   .byte lo(q0),lo(q0+1),lo(q0+2),lo(q0+3),lo(q0+4)
phi1:   .byte hi(q0),hi(q0+1),hi(q0+2),hi(q0+3),hi(q0+4)
q0:     .byte 6,7,8,9,10
end:
"""


def test_a_block_of_one_segment_per_state_is_indexed_directly(prefix, tmp_path):
    """With the facts, a block of one run each state lays out as one segment, its own span, is
    indexed by the address less that span's origin, with no part search."""
    img, labels, loaded = T.assemble(SPANS)
    ents, states, name = started(img, labels, ("init", "play"), [0, 1])
    facts = proof(img, labels, ("init", "play"), accs=[0, 1])
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        loaded=loaded,
        states=states,
        prologue=name,
        prefix=prefix,
        proof=facts,
        header="t.h",
    )
    hs = info["headers"]
    for a, org in ((0, labels["p0"]), (1, labels["q0"])):
        assert f"#define O0_0_ORG 0x{org:04X}" in hs[a]
        assert int(re.search(r"#define B0_LEN (\d+)", hs[a])[1]) == labels["plo1"] - labels["plo0"]
    assert "data_at(O0_0, " in c and not re.search(r"\bB\d+r\(|cgen_ix", c)
    plays(tmp_path, img, labels, c, info, 12)


#: :data:`ONERUN` with one-byte patterns, every byte of its run read: nothing to pack.
WHOLE = ONERUN.replace(
    "p0:     .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29",
    "p0:     .byte 1",
)
#: :data:`WHOLE` reading two bytes of each two-byte pattern, at two sites.
TWICE = WHOLE.replace(
    "        STA $C000\n",
    "        STA $C000\n        INY\n        LDA ($FB),Y\n        STA $C001\n",
).replace(
    "p0:     .byte 1\np1:     .byte 30\np2:     .byte 31",
    "p0: .byte 1,2\np1: .byte 3,4\np2: .byte 5,6",
)


@pytest.mark.parametrize("src, reads", [(WHOLE, 1), (TWICE, 2)])
def test_the_reads_through_one_pointer_share_an_object(prefix, tmp_path, src, reads):
    """With the facts, a block of one run each state reads whole is still a block: the
    reads through one pointer read one object, by their offsets, whatever packing saves, and
    no reader is called."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        loaded=loaded,
        states=states,
        prologue=name,
        prefix=prefix,
        proof=facts,
        header="t.h",
    )
    assert info["blocks"] and "B0r(" not in c
    [h] = info["headers"].values()
    assert "O0_1_ORG" not in h and len(re.findall(r"\b(?:data|row)_at\(O0_0,", c)) == reads
    assert int(re.search(r"#define B0_LEN (\d+)", h)[1]) <= labels["end"] - labels["plo"]
    T.play(tmp_path, c, info["headers"], img, labels, [("init", 0)] + [("play", 0)] * 12)


def test_copy_rows_reach_an_instance_inlined_elsewhere():
    """A function an instance was inlined into finds the instance's copies of each of its
    instructions; its own rows stay, and a function with none has every function's."""
    rows = printer.CopyRows({"f0": {0x10: [0x10, 0x20]}, "f1": {0x30: [0x30, 0x40]}})
    assert rows.get("f1", {}).get(0x10, [0x10]) == [0x10, 0x20]
    assert rows.get("f1", {})[0x30] == [0x30, 0x40]
    assert rows.get("play", {}).get(0x30) == [0x30, 0x40]
    assert rows.get("play") is None


def test_a_per_copy_table_is_indexed_by_each_called_copys_own_index():
    """A per-copy table keeps every instance index up to the greatest called, so the copies a
    trap leaves called (here 1 and 2, copy 0's call traps) each read their own entry; an
    index none calls holds a called copy's entry, never one outside the table's object."""
    ks = np.array([1, 2])
    tab = cfunc.by_instance(np.array([0, 0x10, 0x1EF]), ks)
    assert tab.tolist() == [0x10, 0x10, 0x1EF] and tab.size > int(ks.max())


def test_a_read_through_a_pointer_from_the_data_is_proven_by_the_facts(prefix, tmp_path):
    """A read through a pointer from the data goes through the held span's checked reader
    without the facts; with them every address it takes over the song set's runs is known:
    no check, nothing unbounded. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, T.machine_src("zpy"))
    checked = re.compile(r"\b(?:rd|oob_rd|rdC\d+)\(")
    assert checked.search(T.body_of(c0, "play"))
    assert not checked.search(T.body_of(c, "play")) and not info["unbounded"]
    plays(tmp_path, img, labels, c, info, 20)


#: :data:`VOICES` as an entry, each voice's count a read through that voice's own pointer.
POINTER_VOICES = "init:   RTS\n" + VOICES.replace("entry:", "play:")
for _k in range(3):
    POINTER_VOICES = POINTER_VOICES.replace(
        f"INC $2{_k}", f"LDA (${0xF0 + 2 * _k:02X}),Y\n        STA $2{_k}"
    )


def test_a_copy_that_never_ran_its_read_is_a_deopt_there(prefix, tmp_path):
    """The pointer read only the first voice runs is a deopt in the copies that never ran
    it: without the facts the copies fold, with them each copy keeps the shape of its own
    runs and they do not. Both states replay."""
    labels, img, (_, _, plain), (c, _, info) = both(prefix, POINTER_VOICES)
    assert not unrun_traps(plain) and plain["stats"]["instances"] == 1
    assert info["stats"]["instances"] == 0
    assert [pc for pc, _ in unrun_traps(info)] == [labels["n0"], labels["i1"], labels["i2"]]
    plays(tmp_path, img, labels, c, info, 3)


def test_translate_reports_the_lift_phases_it_ran(prefix):
    """``info["phase_times"]`` gives the seconds of each native lift phase this translation ran
    (discovery, the value-set analysis, emission), and nothing of an earlier translation."""
    img, labels, loaded = T.assemble(VOICES)
    ents = [(labels["entry"], "entry")]
    _, _, info = cgen.translate(img, ents, [T.W.IO], (), loaded=loaded, prefix=prefix)
    phases = info["phase_times"]
    assert {"discover", "vsa", "emit"} <= set(phases) and all(s >= 0 for s in phases.values())
    assert not wholeprog.phase_times()


#: Each state's two pointers, which init leaves, into its rows of two tables the entry reads.
SPLIT = """
init:   AND #1
        ASL A
        TAX
        LDA ptrs,X
        STA $FB
        LDA ptrs+1,X
        STA $FC
        LDA ptrs+4,X
        STA $FD
        LDA ptrs+5,X
        STA $FE
        LDA #0
        STA cnt
        RTS
cnt:    .byte 0
play:   LDY cnt
ra:     LDA ($FB),Y
        STA $C000
rb:     LDA ($FD),Y
        STA $C001
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
ptrs:   .byte lo(t1),hi(t1),lo(t1+3),hi(t1+3),lo(t2),hi(t2),lo(t2+3),hi(t2+3)
t1:     .byte 1,2,3,4,5,6
        .byte 9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9
t2:     .byte 7,8,9,10,11,12
end:
"""
#: One pointer each state's init leaves into its own table, the two tables far apart.
FAR = (
    SPLIT.replace("LDA ptrs+4,X", "LDA #0")
    .replace("LDA ptrs+5,X", "LDA #0")
    .replace("rb:     LDA ($FD),Y\n        STA $C001\n", "")
    .replace(
        "        .byte 9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9\n",
        "        .byte 9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9,9\n" * 10,
    )
    .replace("lo(t1+3),hi(t1+3),lo(t2),hi(t2)", "lo(t2),hi(t2),lo(t2),hi(t2)")
)


def objects_of(src, prefix):
    """``(labels, img, c, info)`` of ``src`` translated from both start states with their
    run facts."""
    labels, img, _, (c, _, info) = both(prefix, src)
    return labels, img, c, info


def test_reads_of_separate_tables_are_objects_read_directly(prefix, tmp_path):
    """With the facts, each table a site reads (its states' rows) is an object of its own,
    indexed by the address less its origin in each state's header: no block reader and no part
    search. Both states replay."""
    labels, img, c, info = objects_of(SPLIT, prefix)
    assert not re.search(r"\bB\d+r\(|cgen_ix", c) and c.count("sequence_at(O") == 2
    objs = [o for b in info["block_objects"].values() for o in b["objects"]]
    t1, t2 = labels["t1"], labels["t2"]
    assert sorted(objs) == [(t1, t1 + 6), (t2, t2 + 6)]
    assert all(b["searched"] == 0 for b in info["block_objects"].values())
    for a, h in info["headers"].items():
        assert f"_ORG 0x{t1 + 3 * a:04X}" in h and f"_ORG 0x{t2 + 3 * a:04X}" in h
    plays(tmp_path, img, labels, c, info, 12)


def test_a_pointer_read_through_a_block_reads_its_object_by_a_typed_pointer(prefix, tmp_path):
    """Each object a pointer read reaches through the data block is a pointer to its own
    constant bytes in every state's header, no slice of the block array: the ``.c`` reads
    ``O0_0[...]`` and ``O0_1[...]``, never the block itself. Both states replay."""
    labels, img, c, info = objects_of(SPLIT, prefix)
    names = sorted(set(re.findall(r"\bsequence_at\((O\d+_\d+),", c)))
    assert len(names) == 2 and not re.search(r"\bB\d+[\[,]", c)
    for h in info["headers"].values():
        for n in names:
            assert re.search(rf"#define {n} \(\(const uint8_t \*\)\(B\d+ \+ \d+\)\)", h)
    plays(tmp_path, img, labels, c, info, 12)


def test_placed_blocks_lie_where_their_objects_are_at_their_origins(prefix, tmp_path):
    """``placed``: each object read is its ``Ob_j_AT``; each state's header puts each block,
    built with ``CGEN_PLACED``, at the address where its object lies at that object's origin,
    read at the pointer itself, and else in its array as before. It calls unplaced and
    builds placed."""
    _, _, _, (c0, _, _) = both(prefix, SPLIT)
    labels, img, _, (c, _, info) = both(prefix, SPLIT, placed=True)
    reads = re.compile(r"\bsequence_at\(O\d+_\d+,")
    assert len(re.findall(r"\bO\d+_\d+_AT\(", c)) == len(reads.findall(c0)) == 2
    assert not reads.search(c)
    for a, h in info["headers"].items():
        org = {n: int(v, 16) for n, v in re.findall(r"#define (O\d+_\d+)_ORG (0x\w+)", h)}
        assert len(info["placed"][a]) == 2
        for b, at in info["placed"][a].items():
            o = at["object"]
            [pos] = re.findall(rf"#define {o} \(\(const uint8_t \*\)\(B{b} \+ (\d+)\)\)", h)
            assert at["addr"] == org[o] - int(pos) and at["unfolded"] == {}
            assert f"#define B{b}_ADDR 0x{at['addr']:04X}" in h and h.count(f"B{b}[B{b}_LEN]") == 2
            assert f"#define B{b} ((uint8_t *)B{b}_ADDR)" in h
            view = f"#define {o}_AT(X, K) ({o}[(uint16_t)((X) + (K) - {o}_ORG)])"
            folded = f"#define {o}_AT(X, K) (((uint8_t *)(uintptr_t)(uint16_t)(X))[K])"
            assert h.count(view) == 1 and folded in h
        (tmp_path / f"p{a}").mkdir()
        T.compiled(tmp_path / f"p{a}", c, "#define CGEN_PLACED\n" + h)
    plays(tmp_path, img, labels, c, info, 12)


def placing(spans, sites, runs, block):
    """:func:`cgen.header.placement` of one block ``block`` laid out as ``runs`` with objects
    ``spans`` read by ``sites`` (``{site: object}``)."""
    mem = types.SimpleNamespace(blocks_used={0}, blocks={0: block})
    mod = types.SimpleNamespace(
        uses=types.SimpleNamespace(objects={(0, j) for j in range(len(spans))}),
        block_objects=lambda b: (spans, sites),
    )
    return header.placement(mem, mod, {0: runs}, {})


def test_a_block_of_two_objects_is_placed_at_the_more_read_one():
    """A block of two objects lies where the one more sites read is at its origin; the other's
    origin less where it then lies is reported."""
    spans = [(0x1000, 0x1010), (0x1080, 0x1090)]
    runs = [(0x1000, 0x1010), (0x1080, 0x1090)]
    got = placing(spans, {"s1": 0, "s2": 1, "s3": 1}, runs, (0x1000, 0x1100))
    assert got == {0: {"addr": 0x1070, "object": "O0_1", "unfolded": {"O0_0": -0x70}}}


def test_a_placed_objects_reads_take_off_its_offset_from_where_it_lies():
    """Built with ``CGEN_PLACED``, the object at its origin reads the byte at ``X + K``, one
    an offset from where it lies reads that much past it; built without, each reads its
    view by a 16-bit offset."""
    at = {0: {"addr": 0x1070, "object": "O0_1", "unfolded": {"O0_0": -0x70, "O0_2": 4}}}
    h = header.placed_h(at, {(0, 0), (0, 1), (0, 2)})
    at_ = "#define O0_{}_AT(X, K) (((uint8_t *)(uintptr_t)(uint16_t)(X))[{}])"
    placed, rest = h[: h.index("#else")], h[h.index("#else") :]
    assert h[0] == "#define B0_ADDR 0x1070" and at_.format(1, "K") in placed
    assert at_.format(0, "(K) + 112") in placed and "#define B0 ((uint8_t *)B0_ADDR)" in placed
    assert at_.format(2, "(K) - 4") in placed
    for j in range(3):
        assert f"#define O0_{j}_AT(X, K) (O0_{j}[(uint16_t)((X) + (K) - O0_{j}_ORG)])" in rest


def test_a_block_placed_past_the_address_space_is_refused():
    """A block whose placed address would run it past $FFFF raises."""
    with pytest.raises(ValueError, match="wraps"):
        placing([(0xFFF0, 0xFFF8)], {"s": 0}, [(0xFF00, 0xFF80)], (0xFF00, 0xFFFF))


def test_a_read_whose_states_each_read_one_far_table_is_direct(prefix, tmp_path):
    """A site whose states each read one of two tables far apart reads one object directly,
    each state's header viewing only its own table: no block reader and no part search.
    Both states replay."""
    labels, img, c, info = objects_of(FAR, prefix)
    [blk] = info["block_objects"].values()
    t1, t2 = labels["t1"], labels["t2"]
    assert (blk["direct"], blk["searched"]) == (1, 0)
    assert not re.search(r"\bB\d+r\(|cgen_ix", c)
    for a, t in ((0, t1), (1, t2)):
        h = info["headers"][a]
        assert f"#define O0_0_ORG 0x{t:04X}" in h and "#define O0_0_LEN 3" in h
    plays(tmp_path, img, labels, c, info, 12)


#: One pointer per state 130 bytes apart in a table, each state's rows 140 bytes on from it.
WIDE = (
    FAR.replace("CPY #3", "CPY #140")
    .replace(
        "lo(t1),hi(t1),lo(t2),hi(t2),lo(t2),hi(t2),lo(t2+3),hi(t2+3)",
        "lo(t1),hi(t1),lo(t1+130),hi(t1+130),lo(t1),hi(t1),lo(t1+130),hi(t1+130)",
    )
    .replace("t1:     .byte 1,2,3,4,5,6\n", "t1:\n" + "        .byte 1,2,3,4,5,6,7,8,9,10\n" * 27)
)


def test_a_read_takes_a_16_bit_offset_whatever_its_reach(prefix, tmp_path):
    """A read through a pointer indexes what holds it by a 16-bit offset, whether its proven
    addresses lie within a byte of its start or reach farther: how far a state's read
    reaches is song data. Both states replay."""
    for src, frames in ((SPLIT, 12), (WIDE, 300)):
        labels, img, c, info = objects_of(src, prefix)
        body = T.body_of(c, "play")
        assert "(uint8_t)((" not in body and ("sequence_at(" in body or "CGEN_IX(" in body)
        plays(tmp_path, img, labels, c, info, frames)


#: Each state's two pointers into one table: one walks 140 bytes from the state's start, the other
#: reads a few bytes 20 on from it.
TABLED_CODE = """
init:   AND #1
        ASL A
        TAX
        LDA ptrs,X
        STA $FB
        LDA ptrs+1,X
        STA $FC
        LDA ptrs+4,X
        STA $FD
        LDA ptrs+5,X
        STA $FE
        LDA #0
        STA cnt
        RTS
cnt:    .byte 0
play:   LDY cnt
ra:     LDA ($FB),Y
        STA $C000
        TYA
        AND #3
        TAY
rb:     LDA ($FD),Y
        STA $C001
        LDY cnt
        INY
        CPY #140
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
ptrs:   .byte lo(t1),hi(t1),lo(t1+130),hi(t1+130),lo(t1+20),hi(t1+20),lo(t1+150),hi(t1+150)
t1:
"""
TABLED = "".join([TABLED_CODE, "        .byte 1,2,3,4,5,6,7,8,9,10\n" * 27, "end:\n"])


def test_a_narrow_read_inside_a_wide_object_takes_no_byte_index(prefix, tmp_path):
    """Inside an object a read reaching farther than a byte spans, a read whose proven
    addresses lie within a byte is an object of its own, the facts' bytes it reads, and no
    byte-indexed table: it reads by a 16-bit offset, as the wide one does. Both states
    replay."""
    labels, img, c, info = objects_of(TABLED, prefix)
    t1 = labels["t1"]
    got = sorted(o for b in info["block_objects"].values() for o in b["objects"])
    assert got[0] == (t1, t1 + 270) and len(got) == 2 and t1 < got[1][0] < got[1][1] < t1 + 270
    assert "sequence_at(O0_0, " in c and "sequence_at(O0_1, " in c
    assert "(uint8_t)((" not in c
    plays(tmp_path, img, labels, c, info, 300)


#: The entry jumps through a table of four handlers by a command the state sets: the code gives
#: all four targets, the runs of both states only the first two.
JUMPS = """
init:   AND #$01
        STA cmd
        RTS
play:   LDA cmd
        AND #$03
        ASL A
        TAX
        LDA jt,X
        STA $FB
        LDA jt+1,X
        STA $FC
        JMP ($00FB)
h0:     LDA #$10
        STA $C000
        RTS
h1:     LDA #$11
        STA $C000
        RTS
h2:     LDA #$12
        STA $C000
        RTS
h3:     LDA #$13
        STA $C000
        RTS
jt:     .byte lo(h0),hi(h0),lo(h1),hi(h1),lo(h2),hi(h2),lo(h3),hi(h3)
cmd:    .byte 0
end:
"""


#: :func:`test_cgen.carried_copies` of three voices played after an init that leaves each
#: voice the state's command, 0 or 1.
JUMPERS = "init:   AND #$01\n" + T.carried_copies(3).replace("entry:  ", "        ", 1).replace(
    "v0:", "        RTS\nplay:\nv0:", 1
)


def jump_traps(info):
    """The instructions of ``info``'s traps of a computed jump to a target no run took."""
    return [t["pc"] for t in info["trap_info"].values() if t["kind"] == "ind"]


def test_copies_jumping_through_their_own_tables_keep_the_handlers_the_runs_take(prefix, tmp_path):
    """Copies of a jump through per-copy tables keep every handler the code reaches without
    the facts; with them the handlers the runs took, any other target a deopt at the jump.
    They fold into one instance that switches on the index either way. Both states
    replay."""
    labels, img, (c0, _, plain), (c, _, info) = both(prefix, JUMPERS)
    assert all(f"0xC00{j}" in c0 for j in range(4)) and not jump_traps(plain)
    assert all(f"0xC00{j}" in c for j in range(2)) and "0xC002" not in c and "0xC003" not in c
    assert jump_traps(info) == [labels["v0"]]
    folded = [(i["stats"]["instances"], i["stats"]["instance_copies"]) for i in (plain, info)]
    assert folded == [(1, 3)] * 2 and not info["unbounded"]
    assert re.findall(r"case (\w+):", c) == re.findall(r"case (\w+):", c0)[:2]
    plays(tmp_path, img, labels, c, info, 4)


def test_a_computed_jump_keeps_the_targets_the_runs_take(prefix, tmp_path):
    """A jump through a table keeps all four handlers without the facts; with them the two
    the runs took, any other target a deopt at the jump. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, JUMPS)
    stores = [f"0x{0x10 + k:X}" for k in range(4)]
    assert all(s in c0 for s in stores)
    assert all(s in c for s in stores[:2]) and not any(s in c for s in stores[2:])
    assert jump_traps(info) == [labels["play"]] and not info["unbounded"]
    plays(tmp_path, img, labels, c, info, 4)


def test_an_indirect_reads_own_addresses_are_its_last_slots():
    """An indirect load's own addresses are its data slot's, not its pointer bytes'; a
    store's, a load's with no slots, or one's that start states of unlike code run in another
    mode too, are all its accesses of the kind."""
    acc = {(0x10, False): frozenset({0xFC, 0xFD, 0x1A03, 0x1A13}), (0x20, False): {0x1A00}}
    slots = {(0x10, False, 0): {0xFC}, (0x10, False, 1): {0xFD}, (0x10, False, 2): {0x1A03}}
    slots[(0x10, False, 3)] = {0x1A13}
    image = np.zeros(0x10000, dtype=np.uint8)
    image[0x10], image[0x20], image[0x30] = 0xB1, 0xBD, 0xB1
    mod = types.SimpleNamespace(
        proof=types.SimpleNamespace(accesses=acc, slots=slots),
        access=printer.AccessFacts(image),
    )
    own = printer.Module.own_accesses
    assert own(mod, 0x10, False) == {0x1A13}
    assert own(mod, 0x20, False) == {0x1A00}
    assert own(mod, 0x10, True) == frozenset()
    acc[(0x30, False)] = frozenset({0xFC, 0x2000})
    assert own(mod, 0x30, False) == {0xFC, 0x2000}
    mod.access.forms = {0x10: {0xB1, 0xBD}}
    assert own(mod, 0x10, False) == acc[(0x10, False)]
    image[0x40], acc[(0x40, False)] = 0x81, frozenset({0xFC, 0xFD})
    slots.update({(0x40, False, 0): {0xFC}, (0x40, False, 1): {0xFD}})
    mod.access = printer.AccessFacts(image)
    assert own(mod, 0x40, False) == {0xFC, 0xFD}


#: A register number a table holds, stored as the low byte of the pointer it is written through.
THROUGH = """
init:   LDA #0
        STA n
        RTS
play:   LDY n
        LDA regs,Y
        STA $AA
        LDA #$C0
        STA $AB
        LDX at,Y
        TYA
        STA ($AA,X)
        INC n
        RTS
n:      .byte 0
at:     .byte 0, 0, 0, 0, 2
regs:   .byte 1, 2, 4, 8
end:
"""


def test_an_indirect_stores_pointer_is_read_whole(prefix, tmp_path):
    """The loads of ``STA (zp,X)`` are its pointer's two bytes, whose stores stay."""
    labels, img, _, (c, _, info) = both(prefix, THROUGH)
    plays(tmp_path, img, labels, c, info, 4)


#: A pointer walks a buffer it stores to, past a store its index could take into the code.
WALKER = """
init:   LDA #lo(buf)
        STA $FB
        LDA #hi(buf)
        STA $FC
        LDA #0
        STA n
        RTS
play:   LDX n
        LDY #0
        LDA ($FB),Y
        STA $C000
        TXA
        STA ($FB),Y
        STA tab,X
        INC $FB
        INX
        CPX #4
        BNE keep
        LDA #lo(buf)
        STA $FB
        LDX #0
keep:   STX n
        RTS
n:      .byte 0
tab:    .byte 0,0,0,0
buf:    .byte 9,8,7,6
end:
"""


def test_the_trap_kinds_count_no_static_check_of_a_certified_access(prefix, tmp_path):
    """``info["trap_kinds"]`` counts the guards the printed traps stand for by kind: static
    data checks without facts, none with them. The C replays."""
    labels, img, (*_, bare), (c, _, info) = both(prefix, WALKER)
    static = {"opcode", "codechk", "zone", "stack"}
    assert not static & info["trap_kinds"].keys() and info["unbounded"] == []
    plays(tmp_path, img, labels, c, info, 12)
    assert static & bare["trap_kinds"].keys()
    for i in (info, bare):
        guards = [g["kind"] for t in i["trap_info"].values() for g in t["guards"]]
        assert i["trap_kinds"] == {k: guards.count(k) for k in sorted(set(guards))}


#: A loop whose index is each time the table's byte at the last.
CHAINED = """
init:   STA song
        RTS
play:   LDX #0
each:   INC cnt,X
        LDA cnt,X
        CLC
        ADC song
        STA $C000,X
        LDA next,X
        BMI done
        TAX
        JMP each
done:   RTS
song:   .byte 0
cnt:    .byte 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0
next:   .byte 7,0,0,0,0,0,0,14,0,0,0,0,0,0,255
end:
"""


@pytest.mark.parametrize("certified_", [False, True])
def test_an_index_read_from_a_table_by_the_last_one_varies(prefix, tmp_path, certified_):
    """The interval assumed of a loop's index while its own next value is found leaves nothing
    behind when it fails: the table is read at each index, not as its first byte."""
    labels, img, (c, _, info) = translated(prefix, CHAINED, {} if certified_ else {"proof": False})
    assert re.search(r"v1 = \w+\[[^;]*v1\]", T.body_of(c, "play"))
    plays(tmp_path, img, labels, c, info, 6)


def test_a_byte_the_runs_store_takes_its_orbit_values_at_the_entry():
    """Of the bytes init leaves, one the runs store takes every value the facts' cells give
    it at the entry; one they never store, or whose values they do not bound, none."""
    facts = cfacts.Facts(
        accesses={(0x10, True): frozenset({0x7C, 0x7D}), (0x20, False): frozenset({0x7E})},
        cells={0x7C: {0, 0xFF}},
    )
    free = {0x7C: [0xFF, 0xFF], 0x7D: [1, 1], 0x7E: [2, 2]}
    image = np.zeros(0x10000, dtype=np.uint8)
    assert program.orbit_values(facts, free, image) == {0x7C: [0, 0xFF]}
    assert program.orbit_values(None, free, image) == {}


def test_a_pointer_pair_the_runs_store_takes_its_pointers_at_the_entry():
    """Each byte of a ``(zp),Y`` pair the runs store takes its byte of the pointers its loads
    read through (``bases``), the data access's; the cells' values where they bound it."""
    image = np.zeros(0x10000, dtype=np.uint8)
    image[0x20:0x22] = (0xB1, 0x02)
    facts = cfacts.Facts(
        accesses={(0x10, True): frozenset({0x02, 0x03, 0x04}), (0x20, False): frozenset()},
        bases={(0x20, False, 0): {(0x02, 0)}, (0x20, False, 2): {(0x1A46, 1), (0x2B00, 0)}},
        cells={0x04: {7}},
    )
    free = {0x02: [0x46], 0x03: [0x1A], 0x04: [0]}
    got = program.orbit_values(facts, free, image)
    assert got == {0x02: [0x00, 0x46], 0x03: [0x1A, 0x2B], 0x04: [7]}


#: Each voice's flag bit 5 counts its byte up, then the flag is read again and written: no
#: state sets the bit, so the count never runs.
RELOAD = """
init:   RTS
play:   LDX #$02
loop:   LDA flag,X
        AND #$20
br:     BEQ skip
        INC flag,X
skip:   LDA flag,X
        STA $C000,X
        DEX
        BPL loop
        RTS
flag:   .byte 1,2,3
end:
"""


def test_an_untaken_arm_is_a_deopt_and_the_flag_read_once(prefix, tmp_path):
    """Without the facts the count's arm keeps its store and the flag is read again where
    the arm rejoins; with them the arm no run takes is a deopt, the flag song data no proof
    holds constant, so nothing stores the flag and its one read serves the output."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, RELOAD)
    plain, body = T.body_of(c0, "play"), T.body_of(c, "play")
    read = re.search(r"(\w+) = (\w+\[\w+\]);\n\s*if \(\(\1 & 0x20\) != 0\)", plain)
    assert read, plain
    assert f"{read[2]} = {read[1]} + 1;" in plain and plain.count(read[2]) == 3
    read = re.search(r"(\w+) = (\w+\[\w+\]);\n\s*if \(\(\1 & 0x20\) != 0\)", body)
    assert read, body
    assert unrun_traps(info) == [(labels["br"] + 2, labels["br"])]
    assert body.count(read[2]) == 1 and f", {read[1]});" in body
    plays(tmp_path, img, labels, c, info, 2)


#: :data:`RELOAD` with the flags init's: each start state holds them, play never stores them.
INIT_FLAGS = RELOAD.replace(
    "init:   RTS",
    "init:   LDX #$02\nfill:   LDA seed,X\n        STA flag,X\n        DEX\n        BPL fill\n"
    "        RTS\nseed:   .byte 1,2,3",
)


def test_an_arm_testing_bits_init_leaves_constant_is_dropped(prefix, tmp_path):
    """The flags :data:`RELOAD` tests are init's, its bit clear in every one in every start
    state and no run storing one: the synthetic facts find the arm no run takes unreachable,
    no deopt and no test, and the flag's one read serves the output. Both states replay."""
    labels, img, _, (c, _, info) = both(prefix, INIT_FLAGS, synthetic=True)
    body, br = T.body_of(c, "play"), labels["br"]
    assert [x[:2] for x in info["unreachable"]] == [[br, br + 2]]
    assert not unrun_traps(info) and "trap(" not in body and "0x20" not in body
    plays(tmp_path, img, labels, c, info, 2)


#: Init leaves two bytes per song whose low bits differ, one in each: the bit play tests,
#: their exclusive or, is set in every song, though each byte's differs between the songs.
SONG_BITS = """
init:   AND #$01
        STA lo
        EOR #$01
        STA hi
        RTS
play:   LDA lo
        EOR hi
        AND #$01
br:     BNE out
        STA $C001
out:    STA $C000
        RTS
lo:     .byte 0
hi:     .byte 0
end:
"""


def test_an_arm_testing_bits_that_differ_by_song_stays_a_deopt(prefix, tmp_path):
    """No run takes the arm, but the bytes it tests hold other bits in each song, so no proof
    holds across the start states: the arm is a deopt. Both states replay."""
    labels, img, _, (c, _, info) = both(prefix, SONG_BITS)
    assert unrun_traps(info) == [(labels["br"] + 2, labels["br"])]
    assert not info["unreachable"]
    plays(tmp_path, img, labels, c, info, 2)


#: The entry calls a routine twice that falls into a tail it also branches to where the mode
#: is set; no state sets it, so the branch is never taken. The tail calls a routine of two
#: sites that falls into a second tail the first also reaches by a jump.
SHARED = """
init:   RTS
play:   LDA mode
br:     BNE tail
        JSR sub
        JSR sub
        RTS
sub:    LDA #$02
        STA $C002
tail:   LDA cnt
        STA $C000
        INC cnt
        LDA cnt
        CMP #$05
        BCC more
        JMP rest
more:   LDA #$01
        STA $C001
rest:   LDA cnt
        STA $C003
        RTS
mode:   .byte 0
cnt:    .byte 0
end:
"""


def entries(info):
    """The entry PCs of ``info``'s printed functions, ascending."""
    return sorted(f["entry"] for f in info["provenance"]["functions"].values())


def test_an_untaken_arm_keeps_the_functions_the_code_makes(prefix, tmp_path):
    """The tail the entry reaches only by its untaken arm is still a function of its own, as
    without the facts: the C has the same functions, and the entry's arm no run takes is a
    deopt."""
    labels, img, (_, _, plain), (c, _, info) = both(prefix, SHARED)
    assert entries(info) == entries(plain)
    assert labels["tail"] in entries(info)
    assert unrun_traps(info) == [(labels["tail"], labels["br"])]
    assert "goto" not in c
    plays(tmp_path, img, labels, c, info, 6)


#: Each mode's arm runs into a tail of calls; the set mode's arm also stores the flag where it
#: is set, which no state does, so its store is a trap.
TAILS = """
init:   AND #$01
        STA mode
        RTS
play:   JSR f2
        LDA mode
        BEQ zero
        LDA #$01
        STA $C001
        LDX flag
br:     BEQ tail
        STX $C003
        JMP tail
zero:   LDA #$02
        STA $C002
tail:   JSR f1
        JSR f1
        JMP f2
f1:     INC cnt
        RTS
f2:     LDA cnt
        STA $C000
        RTS
mode:   .byte 0
flag:   .byte 0
cnt:    .byte 0
end:
"""


def test_a_tail_every_path_reaches_prints_once(prefix, tmp_path):
    """The calls every arm runs into print once after the arms rather than at the end of
    each; the store no run makes is a deopt inside its arm."""
    labels, img, _, (c, _, info) = both(prefix, TAILS)
    assert unrun_traps(info) == [(labels["br"] + 2, labels["br"])]
    funcs = info["provenance"]["functions"]
    (f1,) = [n for n, f in funcs.items() if f["entry"] == labels["f1"]]
    body = T.body_of(c, "play")
    assert body.count(f"{f1}();") == 2 and body.count("trap(") == 1
    assert body.rindex(f"{f1}();") > body.rindex("trap(")
    plays(tmp_path, img, labels, c, info, 4)


#: Play steps a counter and hands it to a subroutine through a byte it stores before every
#: load of it, which the subroutine reads and steps; play reads it back.
SCRATCH = """
init:   RTS
play:   LDA cnt
        CLC
        ADC #$01
        AND #$03
        STA cnt
        STA tmp
        JSR sub
        LDA tmp
        STA $C010
        RTS
sub:    LDA tmp
        STA $C011
        INC tmp
        RTS
tmp:    .byte 0
cnt:    .byte 0
end:
"""
#: :data:`SCRATCH` with the subroutine called again, so that it stays a function.
CALLED = SCRATCH.replace("        JSR sub\n", "        JSR sub\n" * 2)
#: :data:`SCRATCH` with each function storing the byte before its own loads of it: play
#: sends the counter through it, the subroutine the counter stepped.
LOCAL = """
init:   RTS
play:   LDA cnt
        CLC
        ADC #$01
        AND #$03
        STA cnt
        STA tmp
        LDA tmp
        STA $C010
        JSR sub
        RTS
sub:    LDA cnt
        STA tmp
        INC tmp
        LDA tmp
        STA $C011
        RTS
tmp:    .byte 0
cnt:    .byte 0
end:
"""


@pytest.mark.parametrize("src", [CALLED, SCRATCH, LOCAL], ids=["crosses", "inlined", "local"])
def test_scratch_is_local_across_calls(prefix, tmp_path, src):
    """A temporary crosses calls in SSA while the persistent counter stays in memory."""
    labels, img, _, (c, h, info) = both(prefix, src)
    aliases = {a["address"]: name for name, a in info["access_aliases"].items()}
    names = {addr: name for name, addr in info["state"]["vars"].items()}
    assert labels["tmp"] not in aliases.keys() | names.keys()
    assert aliases[labels["cnt"]] in c
    assert f'#define {aliases[labels["cnt"]]} ' in h
    plays(tmp_path, img, labels, c, info, 9)


#: :data:`LOCAL` with its bytes at addresses ``tmp`` and ``cnt`` and the pointer pair ``ptr``
#: whose high byte play's caller sets around a call, its low byte the callee.
PLACED = """
init:   RTS
play:   LDA {cnt}
        CLC
        ADC #$01
        AND #$03
        STA {cnt}
        STA {tmp}
        LDA {tmp}
        STA $C010
        JSR sub
        LDA #hi(tab)
        STA $FC
        JSR rd
        RTS
sub:    LDA {cnt}
        STA {tmp}
        INC {tmp}
        LDA {tmp}
        STA $C011
        RTS
rd:     LDA #lo(tab)
        STA $FB
        LDY {cnt}
        LDA ($FB),Y
        STA $C012
        RTS
tab:    .byte 5,6,7,8
end:
"""


def _shape(text):
    """C ``text`` with its memory's names (regions, scalars, data) and constants left out."""
    text = re.sub(r"\b(?:[RC]\d+|S_\w+)\b", "M", text)
    return re.sub(r"\b0x[0-9A-F]+\b|\b\d+\b", "K", text)


def test_storage_does_not_depend_on_the_address_class(prefix, tmp_path, monkeypatch):
    """The same program with its bytes (outside the image) in zero page or past it keeps the
    same bytes memory and prints the same C: the counter whose value lives across calls is
    memory, the byte each function stores first no access, wherever they lie; the pointer
    pair, whose bytes the runs hold scratch, stays memory as a whole, since its high byte's
    value crosses the call into the function reading through it; and both states replay."""
    seen = []
    native = scratch.scratch_bytes

    def scratch_bytes(p, funcs, access):
        got = native(p, funcs, access)
        if p.proof is not None:
            seen.append((set(p.proof.scratch), set(got)))
        return got

    monkeypatch.setattr(rendering, "scratch_bytes", scratch_bytes)
    shapes = []
    for tmp, cnt in (("$F0", "$F1"), ("$2F00", "$2F01")):
        labels, img, _, (c, h, info) = both(prefix, PLACED.format(tmp=tmp, cnt=cnt))
        facts, local = seen[-1]
        assert {0xFB, 0xFC} <= facts and not {0xFB, 0xFC} & local
        assert "_ORG 0x00FB" in h
        shapes.append(_shape(c))
        plays(tmp_path, img, labels, c, info, 9)
    assert shapes[0] == shapes[1]


#: Play steps a counter and stores a mode it then tests from a table whose entries the counter
#: reaches all hold 0, the one past them not.
CONSTANT = """
init:   RTS
play:   LDA mode
        BNE other
        INC cnt
        LDX cnt
        CPX #$04
        BNE keep
        LDX #$00
        STX cnt
keep:   LDA tab,X
        STA mode
        STX $C010
        RTS
other:  LDA #$55
        STA $C011
        RTS
mode:   .byte 0
cnt:    .byte 0
tab:    .byte 0,0,0,0,9
end:
"""


def test_a_byte_holding_one_value_stays_a_byte(prefix, tmp_path):
    """The mode holds 0 on every run, but play stores it: its test and the table read
    storing it stay, and the counter stays; the arm it guards, which no run of the song set
    takes, is a deopt. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, CONSTANT)
    plain, proven = T.body_of(c0, "play"), T.body_of(c, "play")
    assert "0x55" in plain and "R0[0]" in plain
    assert "0x55" not in proven and "table0[" in proven and "latch_cell0 != 0" in proven
    assert unrun_traps(info) == [(labels["other"], labels["play"] + 3)]
    assert "cursor_cell0 = v1 + 1;" in proven
    plays(tmp_path, img, labels, c, info, 9)


#: Play steps a voice over three, compares it against its slot of a per-voice array init fills
#: with 2, then stores 2 there.
INDEXED_CONSTANT = """
init:   LDA #$02
        STA arr
        STA arr+1
        STA arr+2
        RTS
play:   LDX vox
        INX
        CPX #$03
        BNE keep
        LDX #$00
keep:   STX vox
        TXA
        CMP arr,X
        BNE ne
        STA $C010
        BEQ put
ne:     STA $C011
put:    LDA #$02
        STA arr,X
        RTS
vox:    .byte 0
arr:    .byte 0,0,0
end:
"""


def test_an_indexed_access_to_bytes_holding_one_value_stays_a_read(prefix, tmp_path):
    """Every slot of the array holds 2 on every run: the indexed store and the indexed
    compare still read and write the array, as without the facts."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, INDEXED_CONSTANT)
    plain, proven = T.body_of(c0, "play"), T.body_of(c, "play")
    assert "v1 == 2" not in plain
    assert "] = 2;" in proven and "v1 == 2" not in proven
    plays(tmp_path, img, labels, c, info, 9)


def pair_voice(k, after):
    """Voice ``k`` of :data:`PAIRS`: reads through its own zero-page pointer pair, rewinding
    it at the terminator, flips its own byte, then steps the pointer and goes on to ``after``."""
    lo, hi, own = 0x20 + 2 * k, 0x21 + 2 * k, 0x30 + k
    return f"""v{k}:     LDY #0
        LDA (${lo:02X}),Y
        BPL s{k}
        LDA #lo(dat)
        STA ${lo:02X}
        LDA #hi(dat)
        STA ${hi:02X}
        LDA #0
s{k}:     STA $C00{k}
        LDA ${own:02X}
        EOR #1
        STA ${own:02X}
        STA $C01{k}
        INC ${lo:02X}
        BNE {after}
        INC ${hi:02X}
"""


#: Three copies of one voice, each with its pointer pair two bytes past the last copy's and its
#: own byte one past: init points every pair at the data.
PAIRS = (
    "init:   LDX #5\nil:     LDA ptrs,X\n        STA $20,X\n        DEX\n        BPL il\n"
    + "        RTS\nplay:\n"
    + "".join(pair_voice(k, f"v{k + 1}" if k < 2 else "done") for k in range(3))
    + "done:   RTS\n"
    + "ptrs:   .byte lo(dat),hi(dat),lo(dat),hi(dat),lo(dat),hi(dat)\n"
    + "dat:    .byte 1,2,3,$FF\nend:\n"
)


def test_a_per_copy_pointer_pair_is_a_field_of_the_copies(prefix, tmp_path):
    """With the facts, each copy's zero-page pointer pair is two fields over the copies and
    its own byte a third, indexed by the copy index, not the zero page's region at an offset
    a table of the copies gives; without them the region stays. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, PAIRS)
    plain, proven = T.body_of(c0, "f1"), T.body_of(c, "f1")
    assert re.search(r"R0\[1 \+ v\d+\]", plain) and "K0[v1]" in plain
    assert "R0[" not in proven and "K0[" not in proven
    (word,) = info["words"]
    assert f"word({word}, v1)" in proven
    assert [info["state"]["vars"][f"{half}[0]"] for half in info["words"][word]] == [0x20, 0x21]
    assert re.search(r"flag_field0\[v1\] \^ 1", proven)
    plays(tmp_path, img, labels, c, info, 9)


def test_an_unexpressible_patched_code_cell_fails_the_lift():
    """Three bytes darc-cyty decides scalars, one folded access reaching all three: no one
    variable holds them, so the printer keeps them bytes of memory. As data bytes that stands;
    as self-modified instruction bytes the lift refuses them, naming each."""

    ops, other = [0x1129, 0x11B1, 0x1239], 0x2000
    decided = Cells(scalars=[*ops, other])
    found = [(None, None, ops, None), (None, None, [other], None)]
    kept = promotion.expressible(decided, found, np.zeros(0x10000, dtype=np.int8))
    assert sorted(kept.at) == [other]
    promotion.patched_kept(decided, kept, masks.mask(at=[other]))
    with pytest.raises(promotion.UnexpressedCell, match=r"\$1129, \$11B1, \$1239$"):
        promotion.patched_kept(decided, kept, masks.mask(at=[*ops, other]))


def test_a_cell_no_lifted_load_reads_is_unread():
    """Two scalars darc-cyty decides, one read by a lifted load and one only fetched as an
    operand byte the lift never loads: the first stays a cell, the second goes to ``unread``
    with the cells darc-cyty left unread; a load through ``seen`` keeps a cell read."""

    read, fetched, other = 0x1129, 0x11B1, 0x1239
    decided = Cells(scalars=[read, fetched], unread=[other])
    found = [(None, types.SimpleNamespace(name="memref.load"), [read], None)]
    found.append((None, types.SimpleNamespace(name="memref.store"), [fetched], None))
    seen = np.zeros(0x10000, dtype=bool)
    st = promotion.read_in_c(decided, found, seen)
    assert sorted(st.at) == [read] and sorted(st.unread) == [fetched, other]
    seen[fetched] = True
    assert sorted(promotion.read_in_c(decided, found, seen).at) == [read, fetched]


#: Play steps a voice offset over 0, 7 and 14 and counts and flips each voice's two bytes of a
#: record seven bytes long, indexed by the offset.
RECORDS = """
init:   RTS
play:   LDA vox
        CLC
        ADC #7
        CMP #21
        BCC keep
        LDA #0
keep:   STA vox
        TAX
        LDA cnt,X
        CLC
        ADC #1
        AND #3
        STA cnt,X
        STA $C010
        LDA flag,X
        EOR #1
        STA flag,X
        STA $C011
        RTS
vox:    .byte 0
cnt:    .byte 0
flag:   .byte 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0
end:
"""


def test_an_indexed_operand_the_facts_bases_name_is_an_array_of_its_own(prefix, tmp_path):
    """With the facts, each operand a voice's offset indexes (its bases) is an array of its
    own the code reads and writes by name, a pointer into the region at its origin; without
    them the region is indexed at the operand's offset. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, RECORDS)
    plain, proven = T.body_of(c0, "play"), T.body_of(c, "play")
    assert re.search(r"R0\[1 \+ v\d+\]", plain) and re.search(r"R0\[2 \+ v\d+\]", plain)
    assert not re.search(r"R0\[\d \+ v", proven)
    assert "counter0[v1] + 1" in proven and "& 3" in proven
    for n, at in (("counter0", labels["cnt"]), ("flag0", labels["flag"])):
        assert re.search(rf"\b{n}\[v1\] = v\d+;", proven)
        for h in info["headers"].values():
            assert f"#define {n}_ORG 0x{at:04X}" in h
            assert f"#define {n} ((uint8_t *)(R0 + ({n}_ORG - R0_ORG)))" in h
    plays(tmp_path, img, labels, c, info, 9)


#: Init points play's indexed read at its table by patching the read's operand; play steps the
#: index over the table.
PATCHED = """
init:   LDA #lo(tab)
        STA rd+1
        LDA #hi(tab)
        STA rd+2
        RTS
play:   LDX cnt
rd:     LDA $FFFF,X
        STA $C010
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        RTS
cnt:    .byte 0
tab:    .byte 1,2,3,4
end:
"""


def test_a_read_at_a_patched_base_reads_at_the_patched_word(prefix, tmp_path):
    """The operand init patches holds one address on every run, but what init stores there
    another program's data may change: with the facts as without, the read is the region at
    the patched word plus the index, no table the facts' bases name. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, PATCHED)
    plain, proven = T.body_of(c0, "play"), T.body_of(c, "play")
    assert re.search(r"\bW_\w+ \+ R0\[0\]", plain) and "table0" not in plain
    assert re.search(r"\bindexed_at\(\w+, W_\w+, cursor_cell0\)", proven) and "table0" not in proven
    plays(tmp_path, img, labels, c, info, 9)


#: Init points play at a table before or after the code by patching the operands of the two
#: immediate loads play takes the pointer from.
OPERANDS = """
d0:     .byte 1,2,3
init:   AND #1
        TAX
        LDA lows,X
        STA pl+1
        LDA highs,X
        STA ph+1
        RTS
play:
pl:     LDX #0
ph:     LDY #0
        STX $FB
        STY $FC
        LDY cnt
        LDA ($FB),Y
        STA $C010
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
cnt:    .byte 0
lows:   .byte lo(d0),lo(d1)
highs:  .byte hi(d0),hi(d1)
        .org $1100
d1:     .byte 4,5,6
end:
"""


@pytest.mark.parametrize("other", ["$1100", "$1400"])
@pytest.mark.parametrize("access", ["LDA ($FB),Y", "TXA\n        STA ($FB),Y"])
def test_operand_through_a_pointer_and_as_an_immediate(prefix, tmp_path, other, access):
    """The pointer alternates between an immediate operand and a near or distant byte."""
    src = f"""
init:   STA toggle
        RTS
play:   INC direct+1
        INC value+1
        LDA toggle
        EOR #1
        STA toggle
        TAX
        LDA lows,X
        STA $FB
        LDA highs,X
        STA $FC
        LDY #0
        {access}
        STA $C000
value:  LDA #1
        STA $C001
direct: LDA #2
        STA $C002
        RTS
toggle: .byte 0
lows:   .byte lo(value+1),lo(other)
highs:  .byte hi(value+1),hi(other)
        .org {other}
other:  .byte 99
end:
"""
    labels, img, (c, _, info) = translated(prefix, src, {})
    names = {a: name for name, a in info["state"]["vars"].items()}
    assert labels["value"] + 1 in names
    assert f"return &{names[labels['direct'] + 1]};" not in c
    if other == "$1400" and access.startswith("TXA"):
        assert f"return &{names[labels['value'] + 1]};" in c
    assert info["state"]["smc_operands"]["unlifted"] == 0
    plays(tmp_path, img, labels, c, info, 8)


@pytest.mark.parametrize(
    "transient,alternatives,access",
    [(0x8D, (0xAD, 0x4D), "LOAD"), (0xAD, (0x8D, 0x8E), "STORE")],
    ids=["lda-or-eor", "sta-or-stx"],
)
def test_certified_opcode_alternatives_exclude_transient_accesses(transient, alternatives, access):
    """A temporary opcode is overwritten before the instruction fetch on every call."""
    src = f"""
play:   LDA #${transient:02X}
        STA op
        LDA flip
        EOR #1
        STA flip
        TAX
        LDA ops,X
        STA op
op:     .byte ${alternatives[0]:02X},$00,$30
        STA $C010
        RTS
flip:   .byte 0
ops:    .byte ${alternatives[0]:02X},${alternatives[1]:02X}
end:
"""
    img, labels, loaded = T.assemble(src)
    entries = [(labels["play"], "play")]
    facts = proof(img, labels, ("play",))
    pc = labels["op"]
    assert set(facts.fetches[pc]) == set(alternatives)
    for given in (None, facts):
        p, _ = cgen.lift(img, entries, [T.W.IO], proof=given, loaded=loaded)
        expected = set(alternatives) if given else {*alternatives, transient}
        assert set(p.opcodes[pc]) == expected
        accesses = {
            op[0]
            for fn in p.funcs
            for op in emit.ops(fn)
            if op[0] in ("LOAD", "STORE") and op[2][0] == ["c", 0x3000, 2]
        }
        assert accesses == ({access} if given else {"LOAD", "STORE"})
        assert any(lo <= 0x3000 < hi for lo, hi in p.written) == ("STORE" in accesses)


def test_only_invariant_operand_fetches_can_be_constants():
    """A start-state difference, runtime access or externally visible byte precludes folding."""
    states = np.zeros((2, 0x10000), dtype=np.uint8)
    states[1, 0x1003] = 1
    mod = types.SimpleNamespace(
        starts=states,
        paths=cfacts.Facts(fetches={0x1005: (0, 1)}),
        path_accesses={(0x1100, True): {0x1007}},
        live=masks.mask(at=[0x1009]),
        mem=types.SimpleNamespace(vol=masks.mask(at=[0x100B])),
    )
    cells = masks.mask(at=range(0x1000, 0x100C))
    operands, fixed = rendering._operand_masks(mod, cells, range(0x1000, 0x100C, 2))
    assert np.flatnonzero(operands).tolist() == [0x1001, 0x1005, 0x1007, 0x1009, 0x100B]
    assert np.flatnonzero(fixed).tolist() == [0x1001]


def test_a_header_keeps_the_operands_its_code_fetches(prefix, tmp_path):
    """An operand init patches is a byte of the block the ``.c`` reads though no data access of
    the run does: each state's header holds it. Both states replay."""
    labels, img, c, info = objects_of(OPERANDS, prefix)
    for h in info["headers"].values():
        k = re.search(rf"#define R(\d+)_ORG 0x{labels['ph'] + 1:04X}", h).group(1)
        assert re.search(rf"#define R{k} \(B\d+ \+ ", h)
        assert any(
            name in c and view["region"] == f"R{k}" and view["offset"] == 0
            for name, view in info["access_aliases"].items()
        )
    plays(tmp_path, img, labels, c, info, 7)


#: Three voices' unrolled code, which init writes outside the loaded image: one instruction
#: sequence at three addresses, each storing to its own registers.
UNROLLED = """
init:   TAX
        LDA lows,X
        STA $FB
        LDA highs,X
        STA $FC
        LDA #1
        STA c0
        STA c1
        STA c2
        LDX #0
        STX cur
place:  LDA play,X
        STA play,X
        INX
        CPX #done-play
        BNE place
        RTS
c0:     .byte 0
c1:     .byte 0
c2:     .byte 0
cur:    .byte 0
lows:   .byte lo(d0),lo(d1)
highs:  .byte hi(d0),hi(d1)
        .org $1100
d0:     .byte 1,2,3,4,5,6
d1:     .byte 6,5,4,3,2,1
        .org $2000
next:   LDY cur
        LDA ($FB),Y
        INY
        CPY #6
        BNE keep
        LDY #0
keep:   STY cur
        RTS
play:   DEC c0
        BNE v1
        JSR next
        STA $C000
        ASL A
        STA $C001
        AND #3
        CLC
        ADC #1
        STA c0
v1:     DEC c1
        BNE v2
        JSR next
        STA $C007
        ASL A
        STA $C008
        AND #3
        CLC
        ADC #1
        STA c1
v2:     DEC c2
        BNE done
        JSR next
        STA $C00E
        ASL A
        STA $C00F
        AND #3
        CLC
        ADC #1
        STA c2
done:   RTS
end:
"""


def test_a_header_keeps_the_operands_merged_copies_store_through(prefix, tmp_path):
    """The operands of copies printed once are tables of the ``.c`` no data access of the run
    reads: each state's header holds every copy's. Both states replay."""
    img, labels, _ = T.assemble(UNROLLED)
    ents, states, name = started(img, labels, ("init", "play"), [0, 1])
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        loaded=(0x1000, labels["d1"] + 6),
        header="t.h",
        states=states,
        prologue=name,
        prefix=prefix,
        proof=proof(img, labels, ("init", "play"), accs=[0, 1]),
    )
    assert re.search(r"io_write\(word_at\(table\d+, ", c)
    for h in info["headers"].values():
        at = re.findall(r"#define (table\d+)_ORG (0x\w+)", h)
        assert len(at) > 1 and len({a for _, a in at}) == len(at)
        assert all(re.search(rf"#define {t} \(\(const uint8_t \*\)\([BC]0 \+ ", h) for t, _ in at)
    plays(tmp_path, img, labels, c, info, 12)


#: Two bytes read through a pointer of a constant high byte, its low byte a sum past 128.
POINTED = """
init:   LDA #0
        STA cur
        RTS
play:   LDA cur
        CLC
        ADC #2
        AND #6
        STA cur
        CLC
        ADC #lo(tab)
        STA $FB
        LDA #hi(tab)
        ADC #0
        STA $FC
        LDY #0
        LDA ($FB),Y
        STA $C010
        INY
        LDA ($FB),Y
        STA $C011
        RTS
cur:    .byte 0
        .org $11CE
tab:    .byte 1,2,3,4,5,6,7,8
end:
"""


def test_a_pointers_low_byte_is_no_index_of_its_reads(prefix, tmp_path):
    """The low byte of a pointer indexes its constant high byte's page: the run facts' own
    index of the instruction says nothing of its wrap."""
    labels, img, c, info = objects_of(POINTED, prefix)
    assert re.search(r"\(uint8_t\)\(\w+ - 0x32\)", c)
    plays(tmp_path, img, labels, c, info, 9)


#: Each of two voices takes its pointer from per-voice bytes play itself stores there.
RELOADED = """
init:   LDA #0
        STA cnt
        RTS
play:   LDX #1
loop:   LDY song,X
        LDA lows,Y
        STA low,X
        LDA highs,Y
        STA high,X
        LDA low,X
        STA $FB
        LDA high,X
        STA $FC
        LDY cnt
        LDA ($FB),Y
        STA $C010
        DEX
        BPL loop
        INY
        CPY #3
        BNE keep
        LDY #0
keep:   STY cnt
        RTS
cnt:    .byte 0
low:    .byte lo(d0),lo(d1)
high:   .byte hi(d0),hi(d1)
song:   .byte 0,1
lows:   .byte lo(d0),lo(d1)
highs:  .byte hi(d0),hi(d1)
        .org $1100
d0:     .byte 1,2,3
        .byte 9,9,9,9,9,9,9,9,9,9
d1:     .byte 4,5,6
end:
"""


def test_an_address_rebased_on_constant_bytes_is_evaluated_again(prefix, tmp_path):
    """A table read through an index from constant bytes is rebased on its index, and an address
    computed from that read is then folded through the rebased one. Both states replay."""
    labels, img, c, info = objects_of(RELOADED, prefix)
    plays(tmp_path, img, labels, c, info, 7)


#: Two reads through a pointer into a table small enough for zero page, the pointers beside it.
SMALL = """
init:   LDA #0
        STA cnt
        STA vox
        RTS
cnt:    .byte 0
vox:    .byte 0
play:   LDX vox
        LDA lows,X
        STA $FB
        LDA highs,X
        STA $FC
        LDY cnt
        LDA ($FB),Y
        STA $C010
        INY
        LDA ($FB),Y
        STA $C011
        INY
        CPY #6
        BNE keep
        LDA vox
        EOR #1
        STA vox
        LDY #0
keep:   STY cnt
        RTS
        .org $1100
lows:   .byte lo(d0),lo(d1)
highs:  .byte hi(d0),hi(d1)
d0:     .byte 1,2,3,4,5,6
d1:     .byte 4,5,6,7,8,9
end:
"""
#: A program calling the entries, its I/O the machine's.
CALLER = """#include <stdint.h>
void init(void);
void play(uint8_t a);
uint8_t io_read(uint16_t a) { return *(volatile uint8_t *)a; }
void io_write(uint16_t a, uint8_t v) { *(volatile uint8_t *)a = v; }
__attribute__((noreturn)) void trap(uint16_t k) {
  *(volatile uint16_t *)0x400 = k;
  for (;;)
    ;
}
int main(void) {
  init();
  for (;;)
    play(0);
}
"""


def test_a_small_block_read_at_an_address_links(prefix, tmp_path_factory):
    """llvm-mos links a program whose block is small enough for zero page and read at an address
    less the block's origin."""
    _, _, c, info = objects_of(SMALL, prefix)
    files = {"t.c": c, "t.h": info["headers"][0], "main.c": CALLER}
    cmd = ["mos-c64-clang", "-Os", "-o", "t.prg", "t.c", "main.c"]
    done = T.mos(tmp_path_factory, "small-mos", files, cmd)
    assert done.returncode == 0, done.stderr


#: The index of a pointer read steps up from ``first`` to 4 through the byte's wrap or not.
STEPPED = """
init:   LDA #lo(tab)
        STA $FB
        LDA #hi(tab)
        STA $FC
        LDA #first
        STA cnt
        RTS
cnt:    .byte 0
play:   LDY cnt
        INY
        LDA ($FB),Y
        STA $C010
        CPY #4
        BNE keep
        LDY #first
keep:   STY cnt
        RTS
        .org $1100
tab:    .byte 1,2,3,4,5,6
end:
"""


@pytest.mark.parametrize("first", ["$FF", "$00"])
def test_an_objects_index_wraps_where_the_runs_wrap_it(prefix, tmp_path, first):
    """A byte one past another indexes an object as a byte, printed reduced to one only where
    an index the runs take has wrapped."""
    labels, img, c, info = objects_of(STEPPED.replace("first", first), prefix)
    assert "indexed_at(O" in c
    assert bool(re.search(r"\(uint8_t\)\(cursor_state0 \+ 1\)\)", c)) == (first == "$FF")
    plays(tmp_path, img, labels, c, info, 12)


#: Play reads and steps six cells by an index that starts at 42.
HIGH = """
init:   LDA #42
        STA cnt
        LDX #5
fill:   TXA
        STA $3000,X
        DEX
        BPL fill
        RTS
cnt:    .byte 0
play:   LDX cnt
        LDA $3000-42,X
        STA $C010
        CLC
        ADC #3
        STA $3000-42,X
        INX
        CPX #48
        BNE keep
        LDX #42
keep:   STX cnt
        RTS
end:
"""


def test_cells_indexed_from_far_below_them_are_not_in_zero_page(prefix, tmp_path):
    """The array play indexes from 42 below names the section ``.data``, where llvm-mos holds
    that place whole; one it indexes from its start does not."""
    labels, img, c, info = objects_of(HIGH, prefix)
    plays(tmp_path, img, labels, c, info, 12)
    h = info["headers"][0]
    name = next(k for k, a in info["arrays"].items() if a == 0x3000)
    cells = re.search(
        rf"#define {name} \(\(uint8_t \*\)\((R\d+)", " ".join(h.replace("\\\n", " ").split())
    )[1]
    held = re.findall(r'section\("\.data"\)\)\) uint8_t (\w+)\[', h)
    assert set(held) == {cells} and len(info["regions"]) == 1
    assert labels["cnt"] in info["state"]["vars"].values()


@pytest.mark.parametrize(
    "sub, far",
    [
        ("v1 - 32", False),
        ("v1 - 33", True),
        ("(uint16_t)(v1 - 0x2A)", True),
        ("(uint16_t)((uint8_t)(0xF7 + v1) - 0xE8)", True),
        ("v1 + 40", False),
        ("(uint16_t)(p + v1 - R0_ORG)", True),
        ("5 - 60", False),
    ],
)
def test_an_array_is_displaced_by_a_variable_offset_from_below_it(sub, far):
    """Only a variable offset from a place more than the slack below the array, or from an
    address less its origin, displaces it."""
    node = CParser().parse(
        f"typedef int uint16_t, uint8_t; int f(int v1, int p) {{ return R0[{sub}] + K[v1]; }}"
    )
    assert cn.displaced([node], 32) == ({"R0"} if far else set())


#: Play reads a table that lies between its instructions, stepping the index over it.
BETWEEN = """
init:   RTS
play:   LDX cnt
        LDA tab,X
        STA $C010
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        JMP more
tab:    .byte 1,2,3,4
more:   LDA cnt
        STA $C011
        RTS
cnt:    .byte 0
end:
"""


def test_a_table_among_the_code_is_its_own_object(prefix, tmp_path):
    """With the facts, a table the code span holds that only loads read is a table of its own
    at its base, a pointer to constant bytes into the array holding it, indexed plainly by
    the index (its value flow ends the table before the code after it); without them it is
    read through the held span's reader. Both states replay."""
    labels, img, (c0, _, _), (c, _, info) = both(prefix, BETWEEN)
    plain, proven = T.body_of(c0, "play"), T.body_of(c, "play")
    assert re.search(r"\brdC\d+\(", plain)
    assert re.search(r"io_write\(0xC010, table0\[cursor_state0\]\);", proven)
    assert not re.search(r"\bC\d+[\[,]", proven)
    for h in info["headers"].values():
        assert f"#define table0_ORG 0x{labels['tab']:04X}" in h
        assert re.search(r"#define table0 \(\(const uint8_t \*\)\([CR]\d+ \+ \(table0_ORG", h)
    plays(tmp_path, img, labels, c, info, 9)


def scratch_program(entry_ops):
    """A Program of one entry at $1000 whose run facts hold $FB and $FC scratch, the entry
    function's first block ``entry_ops`` then its instruction storing and loading them."""
    image = bytearray(0x10000)
    image[0x1000:0x1006] = bytes([0x85, 0xFB, 0x85, 0xFC, 0xA5, 0xFB])
    proof = cfacts.Facts(
        {(0x1000, True): frozenset({0xFB}), (0x1002, True): frozenset({0xFC})},
        frozenset({0x1000, 0x1002, 0x1004}),
        scratch=frozenset({0xFB, 0xFC}),
    )
    body = [
        ["STORE", None, [["c", 0xFB, 2], ["r", 0, 1]], None, 0x1000],
        ["STORE", None, [["c", 0xFC, 2], ["r", 0, 1]], None, 0x1002],
        ["LOAD", ["u", 0, 2], [["c", 0xFB, 2]], None, 0x1004],
        ["RETURN", None, [], None, 0x1006],
    ]
    blocks = [{"pc": 0x1000, "ops": [*entry_ops, ["BRANCH", None, [], 1, 0]]}]
    blocks.append({"pc": 0x1000, "ops": body})
    p = types.SimpleNamespace(
        proof=proof,
        image=bytes(image),
        entries=[(0x1000, "play")],
        starts=frozenset({0x1000, 0x1002, 0x1004}),
    )
    return p, [{"pc": 0x1000, "blocks": blocks}]


def test_a_byte_some_path_loads_before_storing_is_not_scratch():
    """Every path to a load must store the pair, including paths through helpers."""
    load = ["LOAD", ["u", 1, 2], [["c", 0xFB, 2]], None, 0x0FF0]
    p, funcs = scratch_program([["CBRANCH", None, [["r", 9, 1]], 2, 0x0FF0]])
    funcs[0]["blocks"].append({"pc": 0x0FF0, "ops": [load, ["BRANCH", None, [], 1, 0x0FF0]]})
    assert not scratch.scratch_bytes(p, funcs)
    callee = {
        "pc": 0x2000,
        "blocks": [{"pc": 0x2000, "ops": [load, ["RETURN", None, [], None, 0x2000]]}],
    }
    p, funcs = scratch_program([["CALL", None, [], 1, 0x0FF0]])
    assert not scratch.scratch_bytes(p, funcs + [callee])
    stores = funcs[0]["blocks"][1]["ops"][:2]
    callee["blocks"][0]["ops"][0:1] = stores
    assert scratch.scratch_bytes(p, funcs + [callee]) == {0xFB, 0xFC}
    del funcs[0]["blocks"][1]["ops"][:2]
    assert scratch.scratch_bytes(p, funcs + [callee]) == {0xFB, 0xFC}


def test_the_two_cells_of_a_word_share_one_storage():
    """A pointer pair one of whose bytes stays memory keeps the other there too: the runs
    hold both scratch, but the pair is one word to the instruction reading through it."""
    p, funcs = scratch_program([])
    image = bytearray(p.image)
    image[0x1006:0x1008] = bytes([0xB1, 0xFB])
    p.image, p.starts = bytes(image), p.starts | {0x1006}
    assert scratch.scratch_bytes(p, funcs) == {0xFB, 0xFC}
    p.proof = p.paths = cfacts.Facts(p.proof.accesses, p.proof.executed, scratch=frozenset({0xFB}))
    assert not scratch.scratch_bytes(p, funcs)


def test_a_pointer_byte_read_as_data_is_memory():
    """A ``(zp),Y`` load's own pointer bytes are no memory access of it, but where the runs
    also take one as its data the byte stays memory, as where the facts cannot tell."""
    p, funcs = scratch_program([])
    image = bytearray(p.image)
    image[0x1006:0x1008] = bytes([0xB1, 0xFB])
    p.image, p.starts = bytes(image), p.starts | {0x1006}
    load = ["LOAD", ["u", 1, 1], [["u", 0, 2]], None, 0x1006]
    funcs[0]["blocks"][1]["ops"].insert(3, load)

    def held(data, told=True):
        at = {**p.proof.accesses, (0x1006, False): frozenset({0xFB, 0xFC, *data})}
        slots = {(0x1006, False, i): {a} for i, a in enumerate((0xFB, 0xFC))}
        slots[(0x1006, False, 2)] = frozenset(data)
        facts = cfacts.Facts(
            at, p.proof.executed, scratch=p.proof.scratch, slots=slots if told else None
        )
        p.paths = facts
        return scratch.scratch_bytes(p, funcs)

    assert held({0x1945}) == {0xFB, 0xFC}
    assert not held({0xFC, 0x1945})
    assert not held({0x1945}, told=False)


def test_a_byte_the_runs_do_not_hold_scratch_is_state():
    """A pair every path stores before loading stays memory where the run facts do not hold
    it scratch: some run reads a value an earlier call left there."""
    p, funcs = scratch_program([])
    p.proof = p.paths = cfacts.Facts(p.proof.accesses, p.proof.executed, scratch=frozenset({0xFB}))
    assert scratch.scratch_bytes(p, funcs) == {0xFB}


#: Init points play's indexed store at an array, which lies past a byte play stores too, by
#: patching the store's operand; play steps the index over the array.
PATCHED_STORE = """
init:   LDA #lo(arr)
        STA wr+1
        LDA #hi(arr)
        STA wr+2
        RTS
play:   LDX cnt
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX cnt
        LDA arr,X
        CLC
        ADC #3
wr:     STA $FFFF,X
        STA $C010
        STX pad+2
        RTS
cnt:    .byte 0
pad:    .byte 9,9,9
arr:    .byte 1,2,3,4
end:
"""


def test_a_store_at_a_patched_base_is_offset_from_its_regions_origin(prefix, tmp_path):
    """The store through the patched operand writes the region at the patched word plus
    the index, its index the address less the region's origin: the array the facts' bases
    name is no object of the code's. Both states replay."""
    labels, img, _, (c, _, info) = both(prefix, PATCHED_STORE)
    proven = T.body_of(c, "play")
    store = re.search(r"\bindexed_at\((\w+), W_\w+, v\d+\) = ", proven)
    assert store and info["access_aliases"][store[1]]["absolute"]
    assert "array" not in proven
    plays(tmp_path, img, labels, c, info, 9)


#: Play at $1000 loads $20 and returns where it is not zero: the store and return past the
#: branch's other side never run.
UNRUN = bytes.fromhex("a520f001608d00d460")


@pytest.mark.parametrize("taken, apart", [((), False), ((0x1006,), False), ((0x1006,), True)])
def test_unrun_code_is_code_no_access_takes(taken, apart):
    """The instructions no run takes past an executed branch are code bytes, but for a byte
    some access takes or two start states hold apart; data block runs lose them."""
    image = bytearray(0x10000)
    image[0x1000 : 0x1000 + len(UNRUN)] = UNRUN
    states = np.tile(np.frombuffer(bytes(image), np.uint8), (2, 1))
    states[1, list(taken)] ^= apart
    facts = cfacts.Facts(
        {(0x1000, False): frozenset({0x20, *(() if apart else taken)})},
        frozenset({0x1000, 0x1002, 0x1004}),
        frozenset({(0x1000, 0x1002), (0x1002, 0x1004)}),
    )
    init = (None, types.SimpleNamespace(states=states))
    p = types.SimpleNamespace(image=bytes(image), proof=facts, paths=None, init=init)
    got = program.unrun_code(p)
    assert np.flatnonzero(got).tolist() == sorted({0x1005, 0x1006, 0x1007, 0x1008} - set(taken))
    data = {(0x1010, False): [(0x1000, 0x1010)], (0x1012, False): [(0x1006, 0x1007)]}
    want = (
        [(0x1000, 0x1005), (0x1009, 0x1010)]
        if not taken
        else [(0x1000, 0x1005), (0x1006, 0x1007), (0x1009, 0x1010)]
    )
    assert program._without(data, got) == {  # pylint: disable=protected-access
        (0x1010, False): want,
        **({(0x1012, False): [(0x1006, 0x1007)]} if taken else {}),
    }


def test_certified_field_load_preserves_dynamic_index(prefix, tmp_path):
    """The certified call reads element zero; other aligned calls select other elements."""
    src = T.STRIDED_CALLED.replace(
        "entry:  LDX #0",
        "entry:  AND #15\n        TAY\n        LDA $3000,Y\n        STA $C010\n        LDX #0",
    )
    img, labels, loaded = T.assemble(src)
    c, h, info = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
        header="t.h",
        proof=proof(img, labels, ("entry",)),
    )
    T.play(tmp_path, c, h, img, labels, T.entry_calls([0, 7, 14], 2))
    assert 0x3000 in info["state"]["vars"].values()
    assert "/ 7]" in T.body_of(c, "entry")


def test_adjacent_reads_share_a_table(prefix, tmp_path):
    """Two reads at successive bases with a shared index retain both endpoints."""
    src = WRAP.replace("STA $C010", "STA $C010\n        LDA tab+1,X\n        STA $C011").replace(
        ".byte 1,2,3,4", ".byte 1,2,3,4,5"
    )
    labels, img, (c, _, info) = translated(prefix, src, {})
    _, _, (small, _, meta) = translated(prefix, src, {"compact": True})
    plays(tmp_path, img, labels, c, info, 8)
    base = labels["tab"]
    assert info["provenance"]["shared_views"] == [
        {"base": base + 1, "anchor": base, "name": "table0"}
    ]
    assert "table1" not in c
    plays(tmp_path, img, labels, small, meta, 8)
    assert "table1" in small and not meta["provenance"]["shared_views"]


@pytest.mark.parametrize("src", ["INDXREC", "INDXREC_SITES"])
def test_zero_page_pairs_index_a_view_of_their_records(prefix, tmp_path, src):
    """``(zp,X)`` through pairs init leaves is a constant plus a byte: with the run facts it
    reads and writes its records by that byte, in no block array found by address."""
    labels, img, (c, _, info) = translated(prefix, getattr(T, src), {})
    plays(tmp_path, img, labels, c, info, 4)
    assert not re.search(r"\bB\d+(_IX|r)?\b|\bO\d+_\d+\b", T.body_of(c, "play"))
    assert labels["rec"] in {org for org, _ in info["regions"]} | set(
        info["state"]["vars"].values()
    )


#: Three records 7 bytes apart, their index the loop's, passed down two calls: only the record
#: whose flag is set runs the inner routine's stores. No load reads what is stored at ``rec+2``,
#: between bytes that are read.
PASSED = """
init:   LDA #0
        STA $D418
        RTS
play:   LDX #14
pl:     JSR outer
        INC rec,X
        LDA rec,X
        STA $C000,X
        STA rec+2,X
        JSR outer
        TXA
        SEC
        SBC #7
        TAX
        BPL pl
        RTS
outer:  JSR inner
        LDA rec+3,X
        STA $C001,X
        JSR inner
        RTS
inner:  LDA flag,X
        BEQ id
        LDA rec+1,X
        STA rec,X
        INC rec+3,X
id:     RTS
flag:   .byte 0,0,0,0,0,0,0,1,0,0,0,0,0,0,0
rec:    .byte 1,0,0,4,0,0,0,2,0,0,5,0,0,0,3,0,0,6,0,0,0
end:
"""


def test_an_index_passed_down_calls_keeps_its_records_fields(prefix, tmp_path):
    """A store one record alone runs, two calls below the loop whose counter indexes it, takes
    the counter's values, not the one address its runs take: the records stay fields, in
    compact output too, which drops the store no load reads."""
    labels, img, (c, _, info), (small, _, meta) = translated(prefix, PASSED, {}, {"compact": True})
    plays(tmp_path, img, labels, c, info, 4)
    assert "indexed" not in info["provenance"]["field_reasons"].values()
    rec = labels["rec"]
    assert {rec + 7 * k for k in range(3)} <= set(info["state"]["vars"].values())
    (tmp_path / "small").mkdir()
    plays(tmp_path / "small", img, labels, small, meta, 4)
    assert "/ 7" not in small
    kept = set(meta["state"]["vars"].values())
    assert rec in kept and rec + 2 not in kept


#: A zero-page pointer the entry reads through, then points at the other of two tables.
WORDPTR = """
init:   LDA #0
        STA sel
        LDA #lo(t0)
        STA $FB
        LDA #hi(t0)
        STA $FC
        RTS
play:   LDY #1
        LDA ($FB),Y
        STA $C000
        LDA sel
        EOR #1
        STA sel
        TAX
        LDA plo,X
        STA $FB
        LDA phi,X
        STA $FC
        RTS
sel:    .byte 0
plo:    .byte lo(t0),lo(t1)
phi:    .byte hi(t0),hi(t1)
t0:     .byte 2,4
t1:     .byte 6,8
end:
"""


def test_a_pointer_is_read_as_one_word(prefix, tmp_path):
    """Either output reads a pointer's adjacent bytes as one word."""
    labels, img, (c, _, info), (small, _, meta) = translated(
        prefix, WORDPTR, {"storage": "separate"}, {"compact": True}
    )
    plays(tmp_path, img, labels, c, info, 6)
    (tmp_path / "small").mkdir()
    plays(tmp_path / "small", img, labels, small, meta, 6)
    assert "word_at(" in small and "word_join(" in c
    assert info["state"]["pointer_words"] == meta["state"]["pointer_words"] == {0xFB: 0xFC}
    assert all(h.count("#define word_at(") == 2 for h in meta["headers"].values())


def test_strided_load_without_pc_uses_all_call_offsets(prefix, tmp_path, monkeypatch):
    """A load stripped of its PC still indexes the field by the callee's byte argument."""
    promote = printer.Module.promote
    _, labels, _ = T.assemble(T.STRIDED_CALLED)
    missing = []

    def without_pc(mod):
        for f in mod.funcs:
            for op, _, _ in f.accesses():
                if op.name == "memref.load" and op.pc == labels["rec"]:
                    missing.append(op)
                    op.pc = None
        promote(mod)

    monkeypatch.setattr(printer.Module, "promote", without_pc)
    _, _, info = T.check(prefix, tmp_path, T.STRIDED_CALLED, T.entry_calls([0], 6))
    assert missing
    assert info["state"]["vars"]["V0_f00[2]"] == 0x300E


def folded(iv, per=None):
    """A function whose accesses all lie in ``iv``, or at each copy in its interval of ``per``."""
    return types.SimpleNamespace(
        name="play",
        address=lambda _: None,
        split=lambda _: (0, None),
        addr_iv=lambda _: iv,
        kivs=lambda _: per,
    )


#: Play sets the first voice's high byte, then steps each voice's word: the runs carry in the
#: second voice alone.
CARRIES = """
init:   LDA #0
        STA cnt
        STA lo
        STA lo+1
        STA hi+1
        RTS
play:   INC cnt
        LDA cnt
        AND #7
        STA hi
        LDX #1
voice:  LDA lo,X
        CLC
        ADC by,X
        BCC same
        INC hi,X
same:   STA lo,X
        LDA hi,X
        STA $C000,X
        DEX
        BPL voice
        RTS
cnt:    .byte 0
lo:     .byte 0,0
hi:     .byte 0,0
by:     .byte 0,$90
end:
"""


def test_a_carry_steps_read_made_for_every_voice_reads_every_voices_byte(prefix, tmp_path):
    """The step's load runs for the voices no run carried in too once it is unconditional: the
    byte stored for them stays, and the word is one sum."""
    labels, img, _, (c, _, info) = both(prefix, CARRIES)
    assert info["idioms"]["add"] == 1
    plays(tmp_path, img, labels, c, info, 20)


def test_folded_pointer_blocks_cover_every_voice():
    """A folded load reaches disjoint runs through the different voices' pointers."""
    rows = printer.CopyRows({"voice": {0x1000: [0x1000, 0x1100, 0x1200]}})
    data = {
        (0x1000, False): [(0x2200, 0x2300)],
        (0x1100, False): [(0x2100, 0x2250)],
        (0x1200, False): [(0x2300, 0x2380), (0x2400, 0x2600)],
        (0x1100, True): [(0x2000, 0x2600)],
    }
    mod = types.SimpleNamespace(
        copy_pcs=rows, path_accesses={}, fx=lambda _: types.SimpleNamespace(data=data)
    )
    mod.copy_ivs = functools.partial(printer.Module.copy_ivs, mod)
    func = folded((0x2180, 0x24FF))
    load = mlir.Op("memref.load", [], [], "", [], pc=0x1000)
    assert printer.Module.block(mod, func, load) == [(0x2180, 0x2380), (0x2400, 0x2500)]
    mod.fixed_run = functools.partial(printer.Module.fixed_run, mod)
    mod.path_accesses = {(0x1200, False): {0x01A5, 0x2300}}
    assert printer.Module.block(mod, func, load) == [(0x2180, 0x2380), (0x2400, 0x2500)]
    del data[0x1200, False]
    assert printer.Module.block(mod, func, load) is None
    mod.path_accesses = {(0x1200, False): {0x2240}}
    assert printer.Module.block(mod, func, load) == [(0x2180, 0x2300)]
    mod.path_accesses = {(0x1200, False): {0x01A5}}
    assert printer.Module.block(mod, func, load) is None


def test_a_folded_loads_certified_accesses_are_met_copy_by_copy():
    """An address one copy takes for another of its instruction's reads, in the span of the
    copies' addresses but not that copy's, is none of the load's."""
    rows = printer.CopyRows({"voice": {0x1000: [0x1000, 0x1100]}})
    mod = types.SimpleNamespace(
        copy_pcs=rows,
        proof=types.SimpleNamespace(
            ran=lambda q: True, accesses={(0x1000, False): {0x4B, 0x4C}, (0x1100, False): {0x4C}}
        ),
        discarded=printer.Module.discarded,
        site_extent=lambda f, o: None,
    )
    for name in ("copies_of", "copy_ivs"):
        setattr(mod, name, functools.partial(getattr(printer.Module, name), mod))
    mod.own_accesses = lambda q, store: mod.proof.accesses.get((q, store), ())
    load = mlir.Op("memref.load", [], [], "", [], pc=0x1000)
    apart = folded((0x4B, 0x4D), [(0x4B, 0x4B), (0x4D, 0x4D)])
    assert printer.Module.certified(mod, apart, load) == [0x4B]
    assert printer.Module.certified(mod, folded((0x4B, 0x4D)), load) == [0x4B, 0x4C, 0x4C]


def test_an_io_write_the_paths_keep_to_the_device_touches_no_memory():
    """A store no run takes, by an index the lift does not bound, whose paths address the SID
    alone: no byte of memory is left it. With no address known it may touch any."""
    mod = types.SimpleNamespace(
        extents=None, addr_sets={(0x1000, True): [(0xD404, 0xD405)]}, copy_pcs=printer.CopyRows({})
    )
    mod.mem = types.SimpleNamespace(io=np.zeros(0x10000, dtype=bool), loaded=(0x1000, 0x2000))
    mod.mem.io[0xD400:0xD800] = True
    mod.mem.is_volatile = lambda lo, hi: bool(mod.mem.io[lo : hi + 1].all())
    mod.certified = mod.block = mod.run_of = lambda f, o: None
    for name in ("copies_of", "io_set", "io_memory", "extent"):
        setattr(mod, name, functools.partial(getattr(printer.Module, name), mod))
    func = folded((0, 0xFFFF))
    func.proven_iv = lambda o: None
    store = mlir.Op("func.call", [], ["%a", "%v"], "callee = @io_write", [], pc=0x1000)
    assert not printer.Module.touched(mod, func, store, 0, 0xFFFF, None)[0]
    mod.addr_sets = {}
    mod.addr_set = lambda f, o, calls=True: []
    assert printer.Module.touched(mod, func, store, 0, 0xFFFF, None)[0] == [(0, 0xFFFF)]


def test_a_folded_loads_address_set_is_every_copys():
    """The address set of a folded load joins its copies'; it has none where a copy that
    takes several has none, a copy whose index the code fixes adds its one address, and a
    copy no path runs adds nothing. A load of the copies' operand bytes has none."""
    rows = printer.CopyRows({"voice": {0x1000: [0x1000, 0x1100, None]}})
    sets = {(0x1000, False): [(0x2200, 0x2300)], (0x1100, False): [(0x2300, 0x2310)]}
    mod = types.SimpleNamespace(
        copy_pcs=rows,
        path_accesses={(0x1100, False): {0x2300, 0x2305}},
        fx=lambda _: types.SimpleNamespace(addr_sets=sets),
    )
    mod.copy_ivs = functools.partial(printer.Module.copy_ivs, mod)
    mod.fixed_run = functools.partial(printer.Module.fixed_run, mod)
    func = folded((0x0000, 0xFFFF))
    load = mlir.Op("memref.load", [], [], "", [], pc=0x1000)
    assert printer.Module.addr_set(mod, func, load) == [(0x2200, 0x2310)]
    del sets[0x1100, False]
    assert not printer.Module.addr_set(mod, func, load)
    mod.path_accesses = {(0x1100, False): {0x2350}}
    assert printer.Module.addr_set(mod, func, load) == [(0x2200, 0x2300), (0x2350, 0x2351)]
    mod.path_accesses = {}
    assert printer.Module.addr_set(mod, func, load) == [(0x2200, 0x2300)]
    operands = folded((0x1001, 0x1101), [(0x1001, 0x1001), (0x1101, 0x1101), (0, 0xFFFF)])
    assert not printer.Module.addr_set(mod, operands, load)
    alone = folded((0x2200, 0x22FF), [(0x2200, 0x220F), (0x2210, 0x22FF)])
    mod.copy_pcs = printer.CopyRows({})
    assert printer.Module.addr_set(mod, alone, load) == [(0x2200, 0x2300)]


PAGES = (0x2000, 0x2FFF)


@pytest.mark.parametrize(
    "op, iv, given, want",
    [
        (
            "func.call",
            PAGES,
            {"io": [0x40, 0x41, 0x50]},
            ("io", PAGES, [(0x40, 0x41), (0x50, 0x50)]),
        ),
        ("memref.load", PAGES, {"block": [(0x2100, 0x2110)]}, ("block", PAGES, [(0x2100, 0x210F)])),
        ("memref.store", (0x2000, 0x20FE), {}, ("span", (0x2000, 0x20FE), [(0x2000, 0x20FE)])),
        (
            "memref.store",
            PAGES,
            {"run": (0x1F00, 0x2010), "set": [(0x2000, 0x2800)]},
            ("span", (0x2000, 0x2010), [(0x2000, 0x2010)]),
        ),
        (
            "memref.store",
            PAGES,
            {"run": (0x2100, 0x2400)},
            ("array", (0x2100, 0x2400), [(0x2100, 0x2400)]),
        ),
        (
            "memref.store",
            PAGES,
            {"set": [(0x2000, 0x2800)], "per": [(0x2000, 0x2001), (0x2F00, 0x2FFF)]},
            ("copies", PAGES, [(0x2000, 0x2001), (0x2F00, 0x2FFF)]),
        ),
        (
            "memref.load",
            PAGES,
            {"set": [(0x2000, 0x2800)], "hull": (0x2000, 0x2900, 0, 0)},
            ("pointer", PAGES, [(0x2000, 0x27FF)]),
        ),
        (
            "memref.load",
            PAGES,
            {"set": [(0x2000, 0x2800)], "hull": (0x2000, 0x2900, 0, 0), "idle": True},
            ("set", PAGES, [(0x2000, 0x27FF)]),
        ),
        (
            "memref.load",
            PAGES,
            {"hull": (0x2000, 0x2900, 0, 0)},
            ("pointer", PAGES, [(0x2000, 0x2900)]),
        ),
        ("memref.load", PAGES, {"seen": [0x2004]}, ("pointer", PAGES, [])),
        ("memref.store", PAGES, {"seen": [0x2004]}, ("any", PAGES, [(0, 0xFFFF)])),
    ],
    ids="io block span clipped array copies pointer-set idle-set hull certified any".split(),
)
def test_the_extent_of_an_access_is_its_first_bound(op, iv, given, want):
    """What an access may touch is by the first bound that holds, its interval met with the
    lift's: a store bounded to a few bytes of its array is a span whatever its address set, the
    copies' own bytes come before one, a load's set outside the program is its pointer's
    unless no run takes it, and only a load is bounded by the runs alone."""
    mod = types.SimpleNamespace(
        io_memory=lambda f, o: given.get("io"),
        block=lambda f, o: given.get("block"),
        run_of=lambda f, o: given.get("run"),
        addr_set=lambda f, o, calls: given.get("set", []),
        reach_of=lambda f, o, hulls: given.get("hull") if hulls == "reach" else None,
        proven_set=lambda f, o: given.get("seen"),
        idle=lambda f, o: given.get("idle", False),
        mem=types.SimpleNamespace(loaded=(0x1000, 0x1800), code=np.zeros(0x10000, dtype=bool)),
    )
    func = types.SimpleNamespace(proven_iv=lambda o: None)
    access = mlir.Op(op, [], [], "", [], pc=0x1000)
    assert printer.Module.extent(mod, func, access, iv, given.get("per")) == want


#: Three seven-byte output records of one routine.
VOICE_RECORDS = "".join(
    f"c{k}:     LDA #$0{k}\n        STA $C00{k}\n        NOP\n        NOP\n" for k in range(3)
)


def patched_voices(step, body, flags, tail=""):
    """Three unrolled seven-byte output records whose immediates a loop over X = 0, 7, 14 writes
    by ``step``, ``body`` run before it where the voice's flag is set."""
    return f"""
init:   STA $C010
        RTS
play:
{VOICE_RECORDS}
        LDX #$00
lp:     LDA flag,X
        BEQ all
{body}
all:    {step}
        LDA nxt,X
        TAX
        BPL lp
        RTS
flag:   .byte {flags[0]},0,0,0,0,0,0,{flags[1]},0,0,0,0,0,0,{flags[2]}
nxt:    .byte 7,0,0,0,0,0,0,14,0,0,0,0,0,0,$FF
{tail}end:
"""


COUNT_ALL = "INC cnt,X\n        LDA cnt,X\n        STA c0+1,X"
COUNTS = "cnt:    .byte 1,0,0,0,0,0,0,2,0,0,0,0,0,0,3\n"
#: A store the runs make for one voice, of a field every voice's store writes.
ONE_VOICE_STORE = patched_voices(
    COUNT_ALL, "        LDA #$55\n        STA c0+1,X", (0, 1, 0), COUNTS
)
#: The records, each written from another register: no copies of one routine.
MIXED_RECORDS = "".join(
    f"c{k}:     LD{r} #$0{k}\n        ST{r} $C00{k}\n        NOP\n        NOP\n"
    for k, r in enumerate("AXY")
)
#: A read-modify-write the runs make for two voices, its index any byte below $80 to the code.
LOADED_VOICES = f"""
init:   STA $C010
        LDA #$07
        STA nxt
        LDA #$0E
        STA nxt+7
        LDA #$FF
        STA nxt+14
        RTS
play:
{MIXED_RECORDS}
        LDX #$00
lp:     LDA flag,X
        BEQ all
        INC c0+1,X
all:    {COUNT_ALL}
        INC nxt,X
        DEC nxt,X
        LDA nxt,X
        BMI out
        TAX
        BPL lp
out:    RTS
flag:   .byte 1,0,0,0,0,0,0,0,0,0,0,0,0,0,1
nxt:    .byte 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0
{COUNTS}end:
"""

#: Three unrolled counts, the third off: its operand is constant code no run writes, and a loop's
#: closing branch has the shape of the first two's.
TWO_OF_THREE_COPIES = (
    "init:   STA $C010\n        RTS\nplay:\n"
    + "".join(f"""c{k}:     LDA #${v}
        BEQ r{k}
        BMI n{k}
        DEC c{k}+1
        JMP n{k}
r{k}:     LDY s{k}
        LDA tab,Y
        STA c{k}+1
        INC s{k}
        LDX #${k}
        JSR put
n{k}:
""" for k, v in enumerate(("07", "03", "FF")))
    + """        LDX #$02
lp:     LDA s0,X
        STA $C000,X
        TXA
        SEC
        SBC #$01
        TAX
        BMI out
        JMP lp
out:    RTS
put:    LDA s0,X
        STA $C008,X
        RTS
s0:     .byte 0
s1:     .byte 1
s2:     .byte 2
tab:    .byte 1,2,1,3,1,2,1,2,1,2,1,2
end:
"""
)

#: One routine called for each voice, writing an operand the runs reach for the first only.
ONE_VOICE_CALLED = f"""
init:   STA $C010
        RTS
play:
{VOICE_RECORDS}
        LDX #$00
        JSR sub
        LDX #$07
        JSR sub
        LDX #$0E
sub:    LDA flag,X
        BEQ no
        INC cnt,X
        LDA cnt,X
        STA c0+1,X
no:     LDA cnt,X
        STA $C020,X
        RTS
flag:   .byte 1,0,0,0,0,0,0,0,0,0,0,0,0,0,0
cnt:    .byte 1,0,0,0,0,0,0,2,0,0,0,0,0,0,3
end:
"""


#: Two `JSR`s through patched operands take the same targets; the second starts a routine called
#: elsewhere, so it is no dispatch function's own site.
PATCHED_CALL_FIRST = """
init:   STA $C010
        RTS
play:
c0:     LDA #$00
        INC c0+1
        AND #$01
        TAX
        LDA lo,X
        STA sj+1
        STA rt+1
        LDA hi,X
        STA sj+2
        STA rt+2
sj:     JSR $1000
        JSR rt
        RTS
rt:     JSR $1000
        LDA c0+1
        STA $C002
        RTS
ta:     LDA #$11
        STA $C000
        RTS
tb:     LDA #$22
        STA $C001
        RTS
lo:     .byte lo(ta),lo(tb)
hi:     .byte hi(ta),hi(tb)
end:
"""
#: The routine starting with the patched `JSR`, called from elsewhere, is that one's only site.
PATCHED_CALL_ALONE = PATCHED_CALL_FIRST.replace("sj:     JSR $1000\n", "sj:     JMP go\ngo:\n")


#: Start state 0's player never takes its branch; the side starts inside an instruction the other
#: state's player runs, whose operand bytes no store writes.
OVERLAID_SIDE = """
init:   AND #$01
        TAX
        LDA lo,X
        STA $FB
        LDA hi,X
        STA $FC
        LDY #$0F
cp:     LDA ($FB),Y
        STA buf,Y
        DEY
        BPL cp
        RTS
play:
c0:     LDA #$00
        STA $C000
        INC c0+1
buf:    .byte 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0
        RTS
lo:     .byte lo(p0),lo(p1)
hi:     .byte hi(p0),hi(p1)
p0:     .byte $A9,$01,$F0,$05,$8D,$01,$C0,$60,$EA,$EA,$EA,$EA,$EA,$EA,$EA,$EA
p1:     .byte $A2,$02,$D0,$04,$EA,$EA,$EA,$EA,$AD
        .byte lo(tab),hi(tab),$8D,$02,$C0,$EA,$EA
tab:    .byte $77
end:
"""

#: Each start state holds its own player at one address, one of them ending in a `JMP (ind)`.
OVERLAID_VECTOR = """
init:   AND #$01
        TAX
        LDA lo,X
        STA $FB
        LDA hi,X
        STA $FC
        LDY #$0F
cp:     LDA ($FB),Y
        STA buf,Y
        DEY
        BPL cp
        LDA #lo(done)
        STA $20
        LDA #hi(done)
        STA $21
        RTS
play:
c0:     LDA #$00
        STA $C000
        INC c0+1
buf:    .byte 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0
done:   RTS
lo:     .byte lo(p0),lo(p1)
hi:     .byte hi(p0),hi(p1)
p0:     .byte $A9,$01,$8D,$01,$C0,$EA,$EA,$6C,$20,$00,0,0,0,0,0,0
p1:     .byte $A2,$02,$8E,$02,$C0,$E8,$8E,$03,$C0,$EA,$60,0,0,0,0,0
end:
"""

#: Play patches both operand bytes of its `JMP (ind)`.
PATCHED_VECTOR = """
init:   STA $C010
        RTS
play:
c0:     LDA #$00
        STA $C000
        INC c0+1
        AND #$02
        TAX
        LDA vecs,X
        STA jm+1
        LDA vecs+1,X
        STA jm+2
jm:     JMP ($1000)
va:     LDA #$11
        STA $C001
        RTS
vb:     LDA #$22
        STA $C002
        RTS
vecs:   .byte lo(wa),hi(wa),lo(wb),hi(wb)
wa:     .byte lo(va),hi(va)
wb:     .byte lo(vb),hi(vb)
end:
"""


@pytest.mark.parametrize(
    "src",
    [
        ONE_VOICE_STORE,
        LOADED_VOICES,
        TWO_OF_THREE_COPIES,
        ONE_VOICE_CALLED,
        PATCHED_CALL_FIRST,
        PATCHED_CALL_ALONE,
        OVERLAID_SIDE,
        OVERLAID_VECTOR,
        PATCHED_VECTOR,
    ],
    ids=[
        "one-voice-store",
        "loaded",
        "copies",
        "called",
        "call-first",
        "call-alone",
        "side",
        "vector",
        "patched-vector",
    ],
)
def test_an_operand_patched_for_some_voices_or_states_is_a_variable(prefix, tmp_path, src):
    """The bytes the runs patch are variables, though the access's code reaches bytes no run
    writes: another voice's, or another start state's player's."""
    labels, img, _, (c, _, info) = both(prefix, src)
    plays(tmp_path, img, labels, c, info, 12)
    assert labels["c0"] + 1 in info["state"]["vars"].values()


#: A counter between the code and an array: the certified hull of the array's store holds the
#: constant byte read there, which no other constant byte follows.
CELL_BEFORE_ARRAY = """
init:   STA $C010
        RTS
play:   DEC cnt
        BPL go
        LDA #2
        STA cnt
go:     LDX #0
        JSR voice
        LDX #1
        JSR voice
        LDX #3
voice:  LDA cnt
        CLC
        ADC arr,X
        STA arr,X
        STA $C000,X
        LDA arr+2
        STA $C001,X
        RTS
cnt:    .byte 2
arr:    .byte 0,0,7,0
end:
"""


def test_a_cell_past_the_last_constant_byte_stays_in_the_code_span(prefix, tmp_path):
    """The constant bytes a store's certified hull holds are data; a cell between them and
    the code is still named from the code span's origin."""
    labels, img, _, (c, _, info) = both(prefix, CELL_BEFORE_ARRAY)
    plays(tmp_path, img, labels, c, info, 9)
    lo, hi = info["code_span"]
    assert labels["cnt"] in info["state"]["vars"].values() and lo <= labels["cnt"] < hi


def spaced_voices(body, bits):
    """Three unrolled voices $12 bytes apart, each two immediates (``v0+1``, ``v0+6``) and its
    state bytes after a jump over them (``s0`` its ``bits`` flag, ``t0``, ``u0``), and ``body``
    run at each flagged voice's offset, last to first."""
    voices = "".join(f"""
v{k}:     LDA #$1{k}
        STA $C00{k}
        LDA #$2{k}
        STA $C01{k}
        JMP w{k}
s{k}:     .byte {bits[k]}
t{k}:     .byte {k + 1}
u{k}:     .byte {k + 5}
        .byte 0,0
w{k}:""" for k in range(3))
    return f"""
init:   STA $C010
        RTS
play:{voices}
        LDX #$24
lp:     LDA s0,X
        BEQ nx
{body}
nx:     TXA
        SEC
        SBC #$12
        TAX
        BCS lp
        RTS
cnt:    .byte 0
end:
"""


#: Both operands swept by the voice's step, its sign turned at the bound.
SWEEP = """        LDA v0+1,X
        SBC t0,X
        STA v0+1,X
        BCS nx
        LDA v0+6,X
        BEQ up
        DEC v0+6,X
        JMP nx
up:     LDA t0,X
        EOR #$80
        STA t0,X"""
#: An operand and a state byte of the voice stored, both past the first voice's table.
STATE_TOO = """        LDA v0+1,X
        ADC t0,X
        STA v0+1,X
        LDA u0,X
        EOR #$1F
        STA u0,X
        STA $C020"""
#: So too where the voice's offset indexes more bytes a scan keeps an array.
STATE_AMONG_BYTES = STATE_TOO + "".join(f"\n        INC $200{k},X" for k in range(6)) + """
        LDY cnt
        INY
        TYA
        AND #$3F
        STA cnt
        TAY
        LDA $2000,Y
        STA $C021"""
#: Every flagged voice's operand read, the second's written by none.
READ_BESIDE = """        LDA u0,X
        CMP #$06
        BEQ rd
        INC v0+1,X
rd:     LDA v0+1,X
        STA $C020,X"""

FETCHING_VOICES = "".join(f"""
v{k}:     LDA #$1{k}
        STA $C00{k}
        LDA #$2{k}
        STA $C01{k}
        LDA #$3{k}
        STA $C02{k}
        NOP
        NOP
        NOP""" for k in range(2))
#: A record's fields stored in turn, each if its flag is set, in another operand of the voice
#: ``X``: copies of one fetch, each reaching its own field.
FETCHED = f"""
init:   STA $C010
        LDA #lo(rec)
        STA $FB
        LDA #hi(rec)
        STA $FC
        RTS
play:   LDX #$00
        JSR sub
        LDX #$12
        JSR sub
        LDA at
        EOR #$04
        STA at
{FETCHING_VOICES}
        RTS
sub:    LDY at
        LDA ($FB),Y
        STA $96
        BPL n0
        INY
        LDA ($FB),Y
        STA v0+1,X
n0:     BIT $96
        BVC n1
        INY
        LDA ($FB),Y
        STA v0+6,X
n1:     LDA $96
        AND #$20
        BEQ n2
        INY
        LDA ($FB),Y
        STA v0+11,X
n2:     RTS
at:     .byte 0
rec:    .byte $E0,1,2,3,$A0,7,9,0
end:
"""


@pytest.mark.parametrize(
    "src, patched",
    [
        (spaced_voices(SWEEP, (0, 1, 0)), ("v1",)),
        (spaced_voices(SWEEP, (1, 0, 1)), ("v0", "v2")),
        (spaced_voices(STATE_TOO, (0, 0, 1)), ("v2",)),
        (spaced_voices(STATE_AMONG_BYTES, (1, 0, 1)), ("v0", "v2")),
        (FETCHED, ("v0", "v1")),
    ],
    ids=["one-voice", "outer-voices", "state-too", "state-among-bytes", "fetched"],
)
def test_an_operand_past_a_table_or_of_several_fields_is_a_variable(prefix, tmp_path, src, patched):
    """Operands one indexed store patches past the first voice's table, or copies of one store
    patch, each another operand's."""
    labels, img, (c, _, info) = translated(prefix, src, {"synthetic": True})
    assert {labels[v] + 1 for v in patched} <= set(info["state"]["vars"].values())
    plays(tmp_path, img, labels, c, info, 40)


def test_lifted_index_recovers_a_field_across_unclassified_operands(prefix, tmp_path, monkeypatch):
    """A byte index selects the same operand of each voice without prior field assignments."""
    src = spaced_voices(STATE_TOO, (1, 1, 1)).replace("LDX #$24", "LDX cnt")
    src = src.replace("BCS lp", "BCS next\n        LDA #$24\nnext:   STA cnt")
    monkeypatch.setattr(printer, "decide_cells", lambda *_: Cells())
    labels, img, (c, _, info) = translated(prefix, src, {})
    operands = {labels[f"v{i}"] + 1 for i in range(3)}
    names = {k for k, a in info["state"]["vars"].items() if a in operands}
    assert len(names) == 3 and len({k.split("[")[0] for k in names}) == 1
    plays(tmp_path, img, labels, c, info, 12)


def test_an_operand_read_beside_a_constant_one_is_its_tables(prefix, tmp_path):
    """An operand patched past the first voice's, read by an index another voice's constant
    operand is read by too, is an entry of one array over the voices' operands."""
    src = spaced_voices(READ_BESIDE, (0, 1, 1))
    labels, img, (c, _, info) = translated(prefix, src, {"synthetic": True})
    v1, v2 = labels["v1"] + 1, labels["v2"] + 1
    assert any(o["start"] <= v1 and v2 < o["end"] for o in info["extents"]["objects"])
    assert not info["overruns"] and "cgen_rd" not in c
    plays(tmp_path, img, labels, c, info, 40)


def far_counters(pad):
    """Three copies `pad` bytes apart, each counting in the bytes after it, which play's first
    lines clear by index."""
    src = """init:   STA d0
        STA d1+1
        LDA #1
        STA c0
        STA c1
        STA c2
        RTS
play:   LDA d0
        AND #$07
        CMP #$05
        BNE v0
        LDX #$01
        LDA #$00
clear:  STA d0,X
        STA d1,X
        STA d2,X
        DEX
        BPL clear
"""
    for k in range(3):
        src += f"""v{k}:     DEC c{k}
        BNE w{k}
        INC d{k}
        LDA d{k}
        AND #3
        CLC
        ADC #1
        STA c{k}
        ADC d{k}+1
        STA d{k}+1
        STA ${0xC000 + 7 * k:04X}
        LDA d{k}
        STA ${0xC001 + 7 * k:04X}
w{k}:     JMP v{k + 1}
c{k}:     .byte 0
d{k}:     .byte 0,0
        .byte {", ".join(["0"] * pad)}
"""
    return src + "v3:     RTS\nend:\n"


def test_a_store_at_a_per_copy_pointer_goes_through_it(prefix, tmp_path):
    """Cells of copies further apart than a byte offset reaches are stored to, as they are
    read, at the copy's host pointer, never at that pointer taken for an address."""
    labels, img, c, info = objects_of(far_counters(0x78), prefix)
    assert "*const K" in c
    plays(tmp_path, img, labels, c, info, 12)


def patched_copies(pad):
    """Three copies of a player `pad` bytes apart, each patching two operands of its own by the
    offset in one cell play stores to: no copy's stores reach another's operands. The last
    copy returns before its patched instructions, whose operands no run fetches."""
    copy = """p{k}:     LDX at
        INC st{k}
        LDA st{k}
        STA v{k}-1,X
        INC v{k}+4,X
        LDA v{k}-1,X
        EOR v{k}+4,X
        STA $C02{k}
        {end}
v{k}:     LDA #$00
        STA $C00{k}
        LDA #$00
        STA $C01{k}
        RTS
st{k}:    .byte {st}
        .byte {gap}
"""
    gap = ", ".join(["0"] * pad)
    return f"""init:   STA $C010
        RTS
{''.join(copy.format(k=k, gap=gap, end='RTS' if k == 2 else 'NOP', st=9 * k * k) for k in range(3))}
play:   INC cnt
        LDA at
        EOR cnt
        EOR cnt
        STA at
        JSR p0
        JSR p1
        JMP p2
cnt:    .byte 0
at:     .byte 2
end:
"""


@pytest.mark.parametrize("pad", [4, 0x120], ids=["near", "far"])
def test_an_operand_only_its_own_copy_patches_is_a_variable(prefix, tmp_path, pad):
    """The operands three copies of a player each patch by index are cells, whether or not one
    index could reach every copy's."""
    labels, img, (c, _, info) = translated(prefix, patched_copies(pad), {"synthetic": True})
    cells = {labels[v] + d for v in ("v0", "v1") for d in (1, 6)}
    assert cells <= set(info["state"]["vars"].values())
    plays(tmp_path, img, labels, c, info, 12)


#: Play patches its operand, and on a command the song never holds loads through a pointer whose
#: bytes the code alone does not bound: its data address is the pointer's own low byte.
OWN_POINTER = """
play:   INC op+1
        INC n
        LDA op+1
        SEC
        SBC n
        STA $FB
        STA $FC
        LDA cmd
        BEQ op
        LDY #$FB
at:     LDA ($FB),Y
        STA $C001
op:     LDA #$05
        STA $C000
        RTS
cmd:    .byte 0
n:      .byte 5
end:
"""


def test_a_synthetic_load_of_its_own_pointer_reaches_no_cell(prefix, tmp_path):
    """The joined facts tell the load's data address from its pointer's bytes, so it is a read
    of the pointer and reaches no code cell."""
    img, labels, loaded = T.assemble(OWN_POINTER)
    facts = proof(img, labels, ("play",))
    syn = synth.synth([bytes(img)], labels["play"], [T.W.IO], facts, quiet=True)
    assert syn.facts.slots[labels["at"], False, 2] == {0xFB}
    ents = [(labels["play"], "play")]
    c, h, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        (),
        header="t.h",
        loaded=loaded,
        prefix=prefix,
        proof=facts,
        synthetic=syn,
    )
    assert labels["op"] + 1 in info["state"]["vars"].values() and "cgen_var" not in c
    T.play(tmp_path, c, h, img, labels, [("play", 0)] * 9)


#: A table that ends where a device begins, read on past its end.
PAST = """
init:   LDA #$00
        STA pos
        RTS
play:   LDY pos
        LDA tab,Y
        STA $C080
        INY
        TYA
        AND #$07
        STA pos
        RTS
pos:    .byte 0
tab:    .byte 17,34,51,68
end:
"""


def test_a_read_runs_take_past_its_table_to_a_device_is_exact(prefix, tmp_path):
    """A read the certified runs take past the array it starts in, to a device's address, reads
    both: no array's reader, which traps past the array."""
    lo, hi = T.assemble(PAST)[2]
    img, labels, loaded = T.assemble(PAST, T.W.IO[0] - (hi - lo))
    assert labels["end"] == T.W.IO[0]
    ents, states, name = started(img, labels, ("init", "play"), [0])
    memories = [s.memory for s in states]
    facts = runfacts.certify(memories, labels["play"], [T.W.IO], inputs=[T.W.IO])
    kw = {"loaded": loaded, "prefix": prefix, "states": states, "prologue": name}
    c, _, info = cgen.translate(img, ents, [T.W.IO], proof=facts, header="t.h", **kw)
    body = T.body_of(c, "play")
    assert "rd(" in body and not re.search(r"\b(?:oob_rd|rd[CR]\d+)\(", body)
    plays(tmp_path, img, labels, c, info, 20, [0])


#: Pointers of a table the image alone gives, two of them to the bytes the return address of a
#: call was pushed to.
STACKED = """
init:   LDA #$00
        STA pos
        RTS
play:   JSR step
        LDX pos
        LDA lo,X
        STA $FB
        LDA hi,X
        STA $FC
        LDY #$00
        LDA ($FB),Y
        STA $C000
        RTS
step:   LDX pos
        INX
        TXA
        AND #$03
        STA pos
        RTS
pos:    .byte 0
lo:     .byte $FC,$FD,lo(data),lo(data+1)
hi:     .byte $01,$01,hi(data),hi(data+1)
data:   .byte 7,9
end:
"""


def test_a_pointer_the_runs_take_to_the_stack_reads_what_was_pushed(prefix, tmp_path):
    """A load through a pointer that reaches the stack page on a run reads the return addresses
    calls left there."""
    img, labels, loaded = T.assemble(STACKED)
    ents, states, name = started(img, labels, ("init", "play"), [0])
    facts = proof(img, labels, ("init", "play"), accs=[0])
    assert 0x01FD in {a for (_, store), at in facts.accesses.items() if not store for a in at}
    kw = {"loaded": loaded, "header": "t.h", "prefix": prefix, "states": states, "prologue": name}
    c, _, info = cgen.translate(img, ents, [T.W.IO], proof=facts, **kw)
    plays(tmp_path, img, labels, c, info, 8, [0])


TABLE_OPERANDS = """
init:   STA cnt
        RTS
play:   LDA cnt
        EOR #1
        STA cnt
        TAX
        LDA plo,X
        STA put+1
        LDA phi,X
        STA put+2
        LDA cnt
        CLC
        ADC #7
put:    STA op0+1
op0:    LDA #0
        STA $C000
op1:    LDY #0
        STY $C001
        RTS
cnt:    .byte 0
plo:    .byte lo(op0+1),lo(op1+1)
phi:    .byte hi(op0+1),hi(op1+1)
end:
"""


@pytest.mark.parametrize(
    "src, direct",
    [
        (TABLE_OPERANDS, True),
        (TABLE_OPERANDS.replace("lo(op0+1),lo(op1+1)", "lo(op1+1),lo(op0+1)"), False),
        (
            TABLE_OPERANDS.replace(
                "init:   STA cnt",
                """init:   STA cnt
        BEQ done
        LDA #lo(op0+1)
        STA plo+1
        LDA #lo(op1+1)
        STA plo
done:""",
            ),
            False,
        ),
    ],
    ids=["ordered", "permuted", "state-dependent"],
)
def test_table_selects_patched_operands(prefix, tmp_path, src, direct):
    """Only a table selecting the operands in order in every state gives the field index."""
    labels, img, (c, _, info) = translated(prefix, src, {"synthetic": True})
    operands = info["state"]["smc_operands"]
    assert operands["fields"] == 2 and operands["unlifted"] == 0
    if direct:
        assert "cgen_var" not in c and re.search(r"io_data_field0\[v\d+\] = ", c)
    plays(tmp_path, img, labels, c, info, 8)

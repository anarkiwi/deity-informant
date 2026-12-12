"""``python -m deity_informant.runfacts``: the start states init leaves, written for
``python -m deity_informant.cgen --state``, and the certified facts' summary of an entry."""

import json

import pytest

import wholeprog_progs as W
from deity_informant import NATIVE, runfacts
from deity_informant.cgen import harness

pytestmark = pytest.mark.skipif(not NATIVE, reason="needs the native extension")

#: Init keeps ``A`` and the entry stores it to the device, counting its calls modulo 4.
SRC = """
init:   STA choice
        RTS
tick:   LDA choice
        STA $C000
        INC cnt
        LDA cnt
        AND #$03
        STA cnt
        RTS
choice: .byte 0
cnt:    .byte 0
end:
"""


@pytest.fixture(name="prog")
def fixture_prog(tmp_path):
    """``(path, labels)`` of :data:`SRC` assembled at $1000 and written raw."""
    img, labels = W.assemble(SRC, 0x1000)
    path = tmp_path / "prog.bin"
    path.write_bytes(bytes(img[0x1000 : labels["end"]]))
    return path, labels


def test_cli_writes_the_states_init_leaves(prog, tmp_path, capsys):
    """Each value of ``A`` gives a state file of its own label, whose memory holds the byte
    init stored and whose stored addresses outside the stack page name it alone."""
    path, labels = prog
    out = tmp_path / "states"
    args = [str(path), "--init", hex(labels["init"]), "--states", "1,2"]
    assert runfacts.main([*args, "--volatile", "0xC000-0xC100", "--write-states", str(out)]) == 0
    written = capsys.readouterr().out.split()
    assert written == [str(out / "1.json"), str(out / "2.json")]
    for a in (1, 2):
        doc = json.loads((out / f"{a}.json").read_text(encoding="utf-8"))
        assert doc["label"] == a
        assert [x for x in doc["stored"] if x >> 8 != 1] == [labels["choice"]]
        assert bytes.fromhex(doc["memory"])[labels["choice"]] == a


def test_cli_prints_the_certified_summary(prog, capsys):
    """The entry's facts are certified from each state init leaves: the summary counts the
    one certificate per state and the instructions the entry ran."""
    path, labels = prog
    args = [str(path), "--init", hex(labels["init"]), "--states", "0,1"]
    assert (
        runfacts.main([*args, "--entry", hex(labels["tick"]), "--volatile", "0xC000-0xC100"]) == 0
    )
    facts, _ = runfacts.proven(
        W.assemble(SRC, 0x1000)[0],
        [labels["tick"]],
        [W.IO],
        labels["init"],
        accs=[0, 1],
    )
    assert capsys.readouterr().out.strip() == str(facts.summary())
    assert len(facts.certificates) == 2 and labels["tick"] in facts.executed


def test_cli_refuses_an_unproven_entry(prog):
    """An entry whose state lies in the volatile ranges has no certified facts: it leans on
    the excluded locations, Unproven, no summary."""
    path, labels = prog
    args = [str(path), "--entry", hex(labels["tick"]), "--volatile", "0x1000-0x1100"]
    with pytest.raises(runfacts.Unproven, match="leans on excluded locations"):
        runfacts.main(args)


def test_one_init_argument_per_replay(tmp_path):
    """A replay calls init with one value of ``A``: two are refused before translating."""
    img, labels = W.assemble(SRC, 0x1000)
    entries = [(labels["init"], "init"), (labels["tick"], "tick")]
    calls = harness.parse_calls("init:0,tick,init:1", {"init", "tick"})
    assert calls == [("init", 0), ("tick", 0), ("init", 1)]
    with pytest.raises(ValueError, match=r"one init argument per replay: .*\[0, 1\]"):
        harness.translate_and_replay(img, entries, [W.IO], calls, tmp_path / "t", init="init")


#: Play steps a counter through a table (an indexed read), a pointer's table (an indirect read
#: through $FB) and a patched jump's table, tests a flag it stores the value it holds, and
#: stores a byte before loading it.
VALUED = """
play:   LDA flag
        BNE skip
        LDX cur
rd:     LDA tab,X
        STA tmp
        LDA ptrs,X
        STA $FB
        LDA #hi(tab)
        STA $FC
        LDY #$01
ind:    LDA ($FB),Y
        ORA tmp
        STA $C010
        LDA jlo,X
        STA jmp+1
        LDA #$00
        STA flag
        INX
        CPX #$04
        BNE keep
        LDX #$00
keep:   STX cur
skip:   RTS
jmp:    JMP j0
j0:     RTS
j1:     RTS
cur:    .byte 0
flag:   .byte 0
tmp:    .byte 0
tab:    .byte 1,2,3,4,5
ptrs:   .byte lo(tab),lo(tab)+1,lo(tab)+2,lo(tab)+3
jlo:    .byte lo(j0),lo(j1),lo(j0),lo(j1)
end:
"""
#: :data:`VALUED` jumping through the patched operand.
VALUED_JUMP = VALUED.replace("keep:   STX cur\n", "keep:   STX cur\n        JSR jmp\n")


def valued_facts(src=VALUED_JUMP):
    """``(facts, labels)`` of ``src`` at $1000, play certified from the image."""
    img, labels = W.assemble(src, 0x1000)
    return runfacts.certify([bytes(img)], labels["play"], [W.IO]), labels


def test_certified_slots_and_bases_place_each_access():
    """An indexed read's slot is the table's four entries, each formed from the operand and
    ``X``; an indirect read's data slot comes after its pointer's two bytes, formed from each
    pointer word and ``Y``; the states' own slots join to them."""
    facts, labels = valued_facts()
    tab, rd, ind = labels["tab"], labels["rd"], labels["ind"]
    assert facts.slots[(rd, False, 0)] == frozenset(range(tab, tab + 4))
    assert facts.bases[(rd, False, 0)] == frozenset((tab, x) for x in range(4))
    assert facts.slots[(ind, False, 0)] == frozenset({0xFB})
    assert facts.slots[(ind, False, 1)] == frozenset({0xFC})
    assert facts.slots[(ind, False, 2)] == frozenset(range(tab + 1, tab + 5))
    assert facts.bases[(ind, False, 2)] == frozenset((tab + k, 1) for k in range(4))
    assert facts.state_slots == (facts.slots,) and facts.state_bases == (facts.bases,)


def test_certified_values_bound_the_feeds_cells_and_the_patched_code():
    """The counter holds its four values and the flag only the one it is stored; the patched
    jump's operand held the targets' low bytes when fetched; the bytes stored before they are
    loaded (the pointer's and the scratch byte) are scratch, the counter and the flag are not."""
    facts, labels = valued_facts()
    assert facts.cells[labels["cur"]] == (0, 1, 2, 3)
    assert facts.cells[labels["flag"]] == (0,)
    lo = labels["jmp"] + 1
    assert facts.fetches == {lo: tuple(sorted({labels["j0"] & 0xFF, labels["j1"] & 0xFF}))}
    assert facts.scratch == {labels["tmp"], 0xFB, 0xFC}
    rec = facts.certificates[0]
    assert rec["fetches"] == 1 and rec["fetches_open"] == [] and rec["slots_open"] == []


def test_a_byte_steering_nothing_is_no_cell():
    """The scratch byte's value steers no address nor transfer: the certificate does not bound
    its values, so it is no cell; never jumped through, the patched operand is no fetch."""
    facts, labels = valued_facts(VALUED)
    assert labels["tmp"] not in facts.cells and labels["flag"] in facts.cells
    assert not facts.fetches
    assert facts.certificates[0]["cells_open"] >= 1

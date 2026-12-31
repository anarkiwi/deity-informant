"""The certified facts the C generator is given (deity_informant_evidence's ``facts.Facts``): one
per start
state, their song data, and the replay harness certifying them."""

import cgenplay
import numpy as np
import pytest
from deity_informant_evidence import runfacts
from deity_informant_evidence.facts import Facts, song_data

import wholeprog_progs as W
from deity_informant import NATIVE, cgen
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


@pytest.mark.parametrize(
    "text, calls, why",
    [
        ("init:0,tick,init:1", [0, 0, 1], r"one init argument per replay: .*\[0, 1\]"),
        ("init:0,tick", [0, 0], "init init needs the start states it leaves"),
    ],
)
def test_a_replay_that_cannot_run_init_is_refused(tmp_path, text, calls, why):
    """A replay calls init with one value of ``A`` and from the start states the caller gives:
    two values, or no states, are refused before translating."""
    img, labels = W.assemble(SRC, 0x1000)
    entries = [(labels["init"], "init"), (labels["tick"], "tick")]
    parsed = harness.parse_calls(text, {"init", "tick"})
    assert parsed == [*zip(("init", "tick", "init"), calls)]
    with pytest.raises(ValueError, match=why):
        harness.translate_and_replay(
            img,
            entries,
            [W.IO],
            parsed,
            tmp_path / "t",
            translation=cgen.Translation(prologue="init"),
        )


def test_facts_must_be_one_per_start_state():
    """Facts of a different count of states than the lift starts from are refused."""
    img, labels = W.assemble(SRC, 0x1000)
    facts = runfacts.certify([bytes(img)], labels["tick"], [W.IO])
    two = Facts(facts.accesses, facts.executed, facts.edges, states=(facts.accesses,) * 2)
    with pytest.raises(ValueError, match="2 states for 1"):
        cgen.lift(
            img, [(labels["tick"], "tick")], [W.IO], loaded=(0x1000, labels["end"]), proof=two
        )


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


@pytest.fixture(name="valued", scope="module")
def fixture_valued():
    """``(image, labels, facts)`` of :data:`VALUED_JUMP`, certified with values."""
    img, labels = W.assemble(VALUED_JUMP, 0x1000)
    return bytes(img), labels, runfacts.certify([bytes(img)], labels["play"], [W.IO])


def test_song_data_is_what_the_runs_load_but_store_or_execute(valued):
    """Song data is every byte the runs load, but the bytes they may store (the counter, the
    flag, the pointer) and the bytes of the instructions they run (the patched jump's operand):
    the tables the code reads, and nothing else, of the facts the lift is given."""
    img, labels, facts = valued
    got = set(np.flatnonzero(song_data(facts, img)).tolist())
    tab, ptrs, jlo = labels["tab"], labels["ptrs"], labels["jlo"]
    assert set(range(tab, tab + 5)) | set(range(ptrs, ptrs + 4)) | set(range(jlo, jlo + 4)) == got
    loads = set().union(*(at for (_, st), at in facts.accesses.items() if not st))
    stores = set().union(*(at for (_, st), at in facts.accesses.items() if st))
    assert got <= loads and not got & stores and labels["jmp"] + 1 not in got


def test_a_play_length_reaches_the_certification(monkeypatch):
    """``cgenplay.start``'s ``length`` is deity_informant_evidence's ``certify(calls=)``; none
    passes nothing."""
    seen = []
    monkeypatch.setattr(
        cgenplay.runfacts, "certify", lambda *a, **kw: seen.append(kw) or cgenplay.facts.Facts()
    )
    image, entries = bytes(0x10000), [(0x1000, "play")]
    for length in (None, 50):
        cgenplay.start(image, entries, [], [], None, True, length=length)
    assert seen == [{}, {"calls": 50}]


def test_certified_command_line_replay(tmp_path, capsys):
    image, labels = W.assemble(SRC, 0x1000)
    binary = tmp_path / "counter.bin"
    binary.write_bytes(image[0x1000 : labels["end"]])
    args = [
        str(binary),
        "--org",
        "0x1000",
        "--entry",
        "0x1000:init",
        "--entry",
        f"{labels['tick']}:tick",
        "--volatile",
        f"{W.IO[0]}-{W.IO[1]}",
        "--init",
        "init",
        "--calls",
        "init:7,tick:0*8",
        "--playroutine-iterator",
        "--proof",
        "--length",
        "8",
        "-o",
        str(tmp_path),
    ]
    assert cgenplay.main(args) == 0
    report = capsys.readouterr().out
    assert "9 calls identical to the reference" in report
    assert "unlifted SMC operand bytes 0 {}" in report
    assert "recovery {" in report and "unclassified_computed_words" in report
    assert (tmp_path / "counter.c").is_file()
    assert (tmp_path / "counter.h").is_file()

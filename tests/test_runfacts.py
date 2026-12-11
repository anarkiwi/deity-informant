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

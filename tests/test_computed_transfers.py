"""Computed transfers the code does not resolve, or resolves short of the certified runs
(``docs/certified.md``, *Computed transfers*): each goes where the runs went."""

import re

import pytest

import test_certified as C
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen

pytestmark = C.pytestmark

#: A command the state sets added to its handler's address, which the code reads from no table;
#: ``{jump}`` stores the address and goes to it.
COMPUTED = """
init:   AND #$01
        ASL A
        ASL A
        ASL A
        STA cmd
        RTS
play:   LDA cmd
        CLC
        ADC #lo(h0)
        {jump}
        RTS
h0:     LDA #$10
        STA $C000
        RTS
        NOP
        NOP
h1:     LDA #$11
        STA $C000
        RTS
cmd:    .byte 0
end:
"""
#: A jump through a pointer, through a patched ``JMP``'s and a patched ``JSR``'s operand (each
#: patched from a target no run takes) and through a pushed address.
COMPUTED_JUMPS = {
    "ind": """STA $FB
        LDA #hi(h0)
        STA $FC
site:   JMP ($00FB)""",
    "jmp": """STA site+1
        LDA #hi(h0)
        STA site+2
site:   JMP play""",
    "jsr": """STA site+1
        LDA #hi(h0)
        STA site+2
site:   JSR play""",
    "rts": """TAX
        DEX
        LDA #hi(h0-1)
        PHA
        TXA
        PHA
site:   RTS""",
}


def certified(prefix, src):
    """``(labels, img, c, info)`` of ``src`` translated from both start states with their run
    facts."""
    img, labels, loaded = T.assemble(src)
    names = ("init", "play")
    ents, states, name = C.started(img, labels, names, [0, 1])
    kw = {"loaded": loaded, "states": states, "prologue": name, "prefix": prefix}
    facts = C.proof(img, labels, names, accs=[0, 1])
    c, _, info = cgen.translate(img, ents, [T.W.IO], (), header="t.h", proof=facts, **kw)
    return labels, img, c, info


@pytest.mark.parametrize("jump", COMPUTED_JUMPS)
def test_a_computed_transfer_the_code_leaves_open_goes_where_the_runs_went(prefix, tmp_path, jump):
    """A computed transfer whose targets the code does not give goes to those the runs of
    both states took, any other a deopt at it. Both states replay."""
    src = COMPUTED.format(jump=COMPUTED_JUMPS[jump])
    labels, img, c, info = certified(prefix, src)
    assert "0x10" in c and "0x11" in c and len(C.jump_traps(info)) == 1
    assert not info["unbounded"]
    C.plays(tmp_path, img, labels, c, info, 4)


#: The entry stores its handler's address into a jump table through a pointer it computes, then
#: jumps through the table: the code reads the table as the image holds it.
REFUTED = """
init:   AND #$01
        ASL A
        STA cmd
        RTS
play:   LDA cmd
        CLC
        ADC #lo(jt)
        STA $FB
        LDA #hi(jt)
        STA $FC
        LDY #$00
        LDA #lo(h2)
        STA ($FB),Y
        LDX cmd
        LDA jt,X
        STA $FD
        LDA jt+1,X
        STA $FE
        JMP ($00FD)
h0:     LDA #$10
        STA $C000
        RTS
h1:     LDA #$11
        STA $C000
        RTS
h2:     LDA #$12
        STA $C000
        RTS
jt:     .byte lo(h0),hi(h0),lo(h1),hi(h1)
cmd:    .byte 0
end:
"""


def test_targets_the_runs_refute_give_way_to_the_runs(prefix, tmp_path):
    """The code gives a jump the targets of its table's image, the runs store another there:
    the jump goes where they went, any other a deopt. Both states replay."""
    labels, img, c, info = certified(prefix, REFUTED)
    assert re.findall(r"0xC000, (\w+)", c) == ["0x12"]
    assert len(C.jump_traps(info)) == 1
    C.plays(tmp_path, img, labels, c, info, 4)

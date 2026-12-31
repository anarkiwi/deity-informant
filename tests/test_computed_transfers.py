"""Computed transfers the code does not resolve, or resolves short of the certified runs
(``docs/certified.md``, *Computed transfers*): each goes where the runs went."""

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


def certified(prefix, src, accs=(0, 1)):
    """``(labels, img, c, info)`` of ``src`` translated from the start states of ``accs`` with
    their run facts."""
    img, labels, loaded = T.assemble(src)
    names, accs = ("init", "play"), list(accs)
    ents, states, name = C.started(img, labels, names, accs)
    facts = C.proof(img, labels, names, accs=accs)
    c, _, info = cgen.translate(
        img,
        ents,
        [T.W.IO],
        translation=cgen.Translation(
            loaded=loaded, states=states, prologue=name, iterator=True, proof=facts
        ),
        output=cgen.Output(prefix=prefix, header="t.h"),
    )
    return labels, img, c, info


def jump_guard(info):
    """The indirect transfer and its allowed destinations."""
    [guard] = [
        g for t in info["trap_info"].values() for g in t.get("guards", []) if g["kind"] == "ind"
    ]
    return guard["at"], set(guard["targets"])


@pytest.mark.parametrize("jump", COMPUTED_JUMPS)
def test_a_computed_transfer_the_code_leaves_open_goes_where_the_runs_went(prefix, tmp_path, jump):
    """A computed transfer whose targets the code does not give goes to those the runs of
    both states took, any other a deopt at it. Both states replay."""
    src = COMPUTED.format(jump=COMPUTED_JUMPS[jump])
    labels, img, c, info = certified(prefix, src)
    assert jump_guard(info) == (labels["site"], {labels["h0"], labels["h1"]})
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
    assert jump_guard(info)[1] == {labels["h2"]}
    C.plays(tmp_path, img, labels, c, info, 4)


#: A routine that goes through ``{jump}`` to the arm its command selects of the tables ``tl`` and
#: ``th`` (its address ``{less}``): the third, which no state's command selects, is code the
#: other arms run past their push.
ARMS = """
init:   AND #$01
        STA cmd
        RTS
play:   JSR step
        JSR step
        RTS
step:   LDA cmd
        AND #$03
        TAX
        {jump}
a0:     LSR A
a1:     PHA
        LDA cmd
a2:     ASL A
        STA $C000
        PLA
        STA $C001
        RTS
tl:     .byte lo(a0{less}),lo(a1{less}),lo(a2{less}),lo(a2{less})
th:     .byte hi(a0{less}),hi(a1{less}),hi(a2{less}),hi(a2{less})
cmd:    .byte 0
end:
"""
#: A branch's and a jump's patched operands, a jump through a pointer and an ``RTS`` through a
#: pushed address, each with what its tables hold less the arm's address.
ARM_JUMPS = {
    "branch": (
        """LDA tl,X
        STA site+1
        LDA #$20
        CLC
site:   BCC a0""",
        "-site-2",
    ),
    "jmp": (
        """LDA tl,X
        STA site+1
        LDA th,X
        STA site+2
        LDA #$20
site:   JMP a0""",
        "",
    ),
    "ind": (
        """LDA tl,X
        STA $FB
        LDA th,X
        STA $FC
        LDA #$20
site:   JMP ($00FB)""",
        "",
    ),
    "rts": (
        """LDA th,X
        PHA
        LDA tl,X
        PHA
        LDA #$20
site:   RTS""",
        "-1",
    ),
}


@pytest.mark.parametrize("kind", ARM_JUMPS)
def test_a_target_no_run_took_gives_code_that_ran_no_stack_height(prefix, tmp_path, kind):
    """The code gives a transfer a target the runs reach another way, at another stack height:
    the transfer leaves there, and the code runs at the height the runs reach it at. Both
    states replay."""
    jump, less = ARM_JUMPS[kind]
    labels, img, c, info = certified(prefix, ARMS.format(jump=jump, less=less))
    assert labels["a2"] in info["jumps"][labels["site"]]
    assert "path" not in {t["kind"] for t in info["trap_info"].values()}
    C.plays(tmp_path, img, labels, c, info, 4)


#: A routine play calls with its count in ``X``, then with each index of the bytes just below its
#: code, and again past a store only synthetic runs make, on a command no state holds.
LEFT_OUT = """
buf:    .byte 0,0,0
play:   INC count
        LDX count
        JSR get
        STA $C001
        LDX #$02
voice:  JSR get
        CMP #$02
        BNE out
st:     STA out+1
        JSR get
out:    LDY #$00
        STA buf,X
        STA $C000
        DEX
        BPL voice
        RTS
init:   AND #$01
        STA row
        RTS
get:    LDY row
        LDA cmds,Y
ret:    RTS
count:  .byte 0
row:    .byte 0
cmds:   .byte 0,1
end:
"""


def test_a_return_to_a_call_the_lift_leaves_out_is_a_return(prefix, tmp_path):
    """The joined facts return to a call past an unproven store, which the lift leaves out: the
    routine's ``RTS`` still returns to its calls, each with its own index, so the store needs
    no check. Both states replay."""
    labels, img, *out = C.translated(prefix, LEFT_OUT, {"synthetic": True})
    c, _, info = out[0]
    assert [labels["ret"], labels["out"]] in [list(e) for e in info["paths"]["edges"]]
    assert [(t["kind"], t["pc"]) for t in info["trap_info"].values()] == [("unrun", labels["st"])]
    C.plays(tmp_path, img, labels, c, info, 4)


#: Where the overlays run, and their size in pages.
RUN, PAGES = 0x2000, 2
#: Init copies the overlay its state selects to ``RUN``, which play calls.
LOADER = """
init:   ASL A
        TAX
        LDA at,X
        STA from+1
        STA more+1
        LDA at+1,X
        STA from+2
        CLC
        ADC #$01
        STA more+2
        LDX #$00
from:   LDA $FF00,X
        STA $2000,X
more:   LDA $FF00,X
        STA $2100,X
        INX
        BNE from
        RTS
play:   JSR $2000
        RTS
"""


def overlay(state, subs):
    """The code of ``state`` at ``RUN``: calls to ``subs`` routines, each of a length of its
    own, so that every other state's lie elsewhere."""
    src = "        NOP\n" * state
    src += "".join(f"        JSR r{k}\n" for k in range(subs)) + "        RTS\n"
    for k in range(subs):
        src += f"r{k}: LDX #${(k * 37 + state * 91) % 256:02X}\n        STX $C000\n"
        src += "        INC count\n" * ((k * (state + 1) + state) % 3)
        src += "        STA $FB\n" * ((k + state) % 2) + "        RTS\n"
    img, labels = T.W.assemble(src + "count: .byte 0\nend:\n", RUN)
    return bytes(img[RUN : labels["end"]]).ljust(0x100 * PAGES, b"\0")


def overlaid(states, subs):
    """:data:`LOADER` with the overlays of ``states`` states."""
    src = LOADER + "at:     .byte " + ",".join(f"lo(v{s}),hi(v{s})" for s in range(states))
    for s in range(states):
        code = overlay(s, subs)
        rows = [code[i : i + 16] for i in range(0, len(code), 16)]
        src += f"\nv{s}:" + "".join("\n .byte " + ",".join(f"${b:02X}" for b in r) for r in rows)
    return src + "\nend:\n"


def test_overlaid_code_is_lifted_as_the_states_hold_it(prefix, tmp_path):
    """Two states run different code at one address: every access is bounded by the state that
    makes it, and both states replay."""
    labels, img, c, info = certified(prefix, overlaid(2, 6))
    assert not info["unbounded"]
    C.plays(tmp_path, img, labels, c, info, 2)


def test_overlays_end_and_mix_no_two_states_code():
    """Five states' overlays: an opcode of one state is never run along another's transfers,
    so the lift ends, and no instruction that never ran is reached."""
    img, labels, loaded = T.assemble(overlaid(5, 20))
    names, accs = ("init", "play"), list(range(5))
    ents, states, name = C.started(img, labels, names, accs)
    facts = C.proof(img, labels, names, accs=accs)
    kw = {"loaded": loaded, "states": states, "prologue": name, "iterator": True, "proof": facts}
    prog, _ = cgen.lift(img, ents, [T.W.IO], **kw)
    ran = {pc for edge in facts.edges for pc in edge}
    assert set(prog.starts) <= ran and len(prog.starts) > 200

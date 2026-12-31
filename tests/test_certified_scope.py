"""What the certified runs show decides the lift's static guards (``docs/certified.md``): each
program's entry, certified for the calls replayed, runs them all with no trap."""

# pylint: disable=import-error,redefined-outer-name

import pytest

import test_certified as C
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant_evidence import provenance, runfacts
from deity_informant import cgen

pytestmark = T.pytestmark


def certified(prefix, src, calls, accs=(0,)):
    """``(labels, image, c, info)`` of ``src``'s ``play`` translated from the states ``init``
    leaves for ``accs`` with the facts of its first ``calls`` calls."""
    img, labels, loaded = T.assemble(src)
    states = provenance.starts(img, labels["init"], [T.W.IO], list(accs))
    facts = runfacts.certify([s.memory for s in states], labels["play"], [T.W.IO], calls=calls)
    c, _, info = cgen.translate(
        img,
        [(labels["play"], "play")],
        [T.W.IO],
        translation=cgen.Translation(
            proof=facts, loaded=loaded, states=states, prologue="init", iterator=True
        ),
        output=cgen.Output(header="t.h", prefix=prefix),
    )
    return labels, img, c, info


def replayed(tmp_path, prefix, src, calls, accs=(0,)):
    """:func:`certified`, each state's calls replayed against the 6502."""
    labels, img, c, info = certified(prefix, src, calls, accs)
    C.plays(tmp_path, img, labels, c, info, calls, accs)
    return labels, c, info


#: A table's commands store through a pointer into RAM or the device.
POINTED = """
init:   LDA #$00
        STA cur
        RTS
play:   LDX cur
        LDA low,X
        STA $FB
        LDA high,X
        STA $FC
        LDA val,X
        LDY #$01
put:    STA ($FB),Y
        LDX cur
        INX
        CPX #$04
        BNE keep
        LDX #$00
keep:   STX cur
        LDA ram+1
        STA $C000
        RTS
cur:    .byte 0
low:    .byte $10,lo(ram),$12,lo(ram)
high:   .byte $C0,hi(ram),$C0,hi(ram)
val:    .byte 1,2,3,4
ram:    .byte 0,0
end:
"""
#: The entry stores the opcode its next call runs, read through a pointer.
TOGGLED = """
init:   LDA #lo(ops)
        STA $FB
        LDA #hi(ops)
        STA $FC
        RTS
play:   LDA $FB
        LSR A
op:     BCC over
        STA $C001
over:   LDY #$00
        LDA ($FB),Y
        STA op
        STA $C000
        INC $FB
        RTS
ops:    .byte $90,$B0,$90,$B0,$90,$B0,$90,$B0
end:
"""
#: A loop pushes, a loop pulls: each instruction runs at several stack heights.
PUSHED = """
init:   RTS
play:   LDX #$03
save:   LDA $80,X
        PHA
        CLC
        ADC #$05
        STA $80,X
        DEX
        BPL save
        LDX #$00
back:   PLA
        STA $C000,X
        INX
        CPX #$04
        BNE back
        RTS
end:
"""
#: As :data:`PUSHED` in a routine called at two heights, a track of commands its depth.
NESTED = """
init:   LDA #$00
        STA pos
        RTS
play:   JSR next
        LDX pos
        CPX #$0C
        BCC some
        LDX #$00
        STX pos
some:   JSR next
        RTS
next:   LDX #$00
        STX $FB
        LDX pos
more:   LDA track,X
        INX
        INC $FB
        CMP #$E0
        BCC note
        PHA
        LDA track,X
        INX
        PHA
        CPX #$00
        BNE more
note:   STX pos
        STA $C000
pull:   DEC $FB
        BNE some2
        RTS
some2:  PLA
        STA $C001
        PLA
        STA $C002
        JMP pull
pos:    .byte 0
track:  .byte $E1,1,$E2,2,5,$E3,3,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20
end:
"""
#: Variables in page 1 while a loop pushes to heights the code alone does not bound.
PAGE1 = """
init:   LDA #$03
        STA $0140
        RTS
play:   LDX $0140
save:   TXA
        PHA
        DEX
        BNE save
        LDX $0140
back:   PLA
        STA $C000
        DEX
        BNE back
        LDA $0140
        EOR #$01
        STA $0140
        RTS
end:
"""
#: The entry reads a byte past the program that nothing stores.
UNSTORED = """
init:   LDA #$05
        STA $3000
        STA $3001
        RTS
play:   LDX #$02
rd:     LDA $3000,X
        STA $C000,X
        DEX
        BPL rd
        INC $3000
        RTS
end:
"""
#: A zero-page index of a loaded byte less a constant wraps in 8 bits.
WRAPPED = """
init:   LDA #$00
        STA n
        RTS
play:   LDX n
        LDY val,X
        LDA at,X
        STA $F0
        LDA cmd,X
        LDX $F0
        CMP #$E8
        BCC done
        SBC #$E7
        STA put+1
put:    STY $00,X
        LDA $07
        STA $C000
        LDA $08
        STA $C001
        LDA n
        EOR #$01
        STA n
done:   RTS
n:      .byte 0
at:     .byte 2,3
cmd:    .byte $EC,$EC
val:    .byte 7,9
end:
"""
#: A loop advances several pointers' low bytes read from a table.
ADVANCED = """
init:   LDA #$00
        STA n
        RTS
play:   LDA tlo
        STA $FA
        LDA thi
        STA $FB
        LDA tlo+1
        STA $FC
        LDA thi+1
        STA $FD
        LDX #$02
add:    LDA n
        ASL A
        CLC
        ADC $FA,X
        STA $FA,X
        DEX
        DEX
        BPL add
        LDY #$00
        LDA ($FA),Y
        STA $C000
        LDA ($FC),Y
        STA $C001
        INC n
        LDA n
        AND #$03
        STA n
        RTS
n:      .byte 0
tlo:    .byte lo(a),lo(b)
thi:    .byte hi(a),hi(b)
a:      .byte 1,2,3,4,5,6,7,8
b:      .byte 11,12,13,14,15,16,17,18
end:
"""
#: A routine writes the locals of a caller's frame through a frame pointer kept in memory.
FRAMED = """
init:   LDA #$00
        STA n
        RTS
play:   LDA #$05
        PHA
        PHA
        TSX
        STX frame
        JSR local
        PLA
        STA $C000
        PLA
        STA $C001
        RTS
local:  LDX frame
        INC n
        LDA n
        STA $0101,X
        CLC
        ADC $0102,X
        STA $0102,X
        RTS
n:      .byte 0
frame:  .byte 0
end:
"""


#: Copies counting in their own tables, further apart than a byte reaches.
FARCOPY = (
    "init:   LDA #$00\n        STA n\n        RTS\nplay:\n"
    + "".join(
        f"v{k}:     LDX n\n        INC d{k}\n        LDA d{k},X\n        STA $C00{k}\n"
        f"        LDA d{k}\n        STA $C01{k}\n        JMP v{k + 1}\n"
        f"d{k}:     .byte 0,1,2,3\n" + "        .byte 0,0,0,0,0,0,0,0\n" * 0x28
        for k in range(3)
    )
    + "v3:     INC n\n        LDA n\n        AND #$03\n        STA n\n        RTS\n"
    "n:      .byte 0\nend:\n"
)


@pytest.mark.parametrize(
    "src,calls",
    [
        (POINTED, 8),
        (TOGGLED, 6),
        (PUSHED, 4),
        (NESTED, 6),
        (PAGE1, 4),
        (UNSTORED, 3),
        (WRAPPED, 4),
        (ADVANCED, 6),
        (FARCOPY, 6),
        (FRAMED, 4),
    ],
    ids="pointed toggled pushed nested page1 unstored wrapped advanced farcopy framed".split(),
)
def test_a_certified_run_never_traps(prefix, tmp_path, src, calls):
    """Replayed for the calls its facts hold, the program writes what the 6502 does."""
    replayed(tmp_path, prefix, src, calls)


#: Each state's own code lies at one address, its calls of ``one`` at other places.
OVERLAID = """
init:   TAX
        BEQ zero
        LDX #$08
copy1:  LDA body1,X
        STA code,X
        DEX
        BPL copy1
        RTS
zero:   LDX #$08
copy0:  LDA body0,X
        STA code,X
        DEX
        BPL copy0
        RTS
play:   LDA #$00
code:   .byte 0,0,0,0,0,0,0,0,0
        STA $C002
        RTS
one:    CLC
        ADC #$01
        STA $C000
        RTS
body0:  .byte $20,lo(one),hi(one),$20,lo(one),hi(one),$EA,$EA,$EA
body1:  .byte $EA,$20,lo(one),hi(one),$EA,$EA,$20,lo(one),hi(one)
end:
"""


def test_each_states_own_code_calls_through_its_own_operands(prefix, tmp_path):
    """A call one state makes checks its own opcode, not that of another state's call."""
    replayed(tmp_path, prefix, OVERLAID, 3, (0, 1))


def test_a_device_store_leaves_the_program_its_constant_bytes(prefix):
    """An I/O store with an address set is no store to RAM of unknown address."""
    labels, _, _, info = certified(prefix, POINTED, 8)
    spans = info["memory"].values()
    assert any(lo <= labels["ram"] + 1 <= hi for lo, hi in spans)
    assert all(labels["cur"] <= lo <= hi < labels["end"] for lo, hi in spans)

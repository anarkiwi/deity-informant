"""Verify execution certificates and replay C programs from each certified state."""

# pylint: disable=unbalanced-tuple-unpacking

import functools

import numpy as np
import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant_evidence import facts as cfacts, provenance, runfacts, synth
from deity_informant import cgen
from deity_informant.cgen import program

pytestmark = T.pytestmark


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
    kw.update(states=states, prologue=name, iterator=True, proof=facts)
    p, _ = cgen.lift(img, ents, [T.W.IO], loaded=loaded, **kw)
    return p, labels


def synthesized(src, entries=("init", "play")):
    """``(image, entries, kw, synthetic)`` of ``src``: its translate arguments with the song
    set's certified facts, and the synthetic facts of play's frontier."""
    img, labels, loaded = T.assemble(src)
    ents, states, name = started(img, labels, entries, [0])
    facts = proof(img, labels, entries, accs=[0])
    syn = synth.synth(states, labels["play"], [T.W.IO], facts, quiet=True)
    kw = {"loaded": loaded, "states": states, "prologue": name, "iterator": True, "proof": facts}
    return img, ents, kw, syn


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
    kw = {"loaded": loaded, "states": states, "prologue": name, "iterator": True}
    out = []
    for v in variants:
        v = v(labels) if callable(v) else v
        v = {**v, "proof": None if v.get("proof") is False else facts}
        if v.get("synthetic") is True:
            v["synthetic"] = synth.synth(states, labels["play"], [T.W.IO], facts, quiet=True)
        out.append(
            cgen.translate(
                img,
                ents,
                [T.W.IO],
                translation=cgen.Translation(**kw, **v),
                output=cgen.Output(header="t.h", prefix=prefix),
            )
        )
    return labels, img, *out


def plays(tmp_path, img, labels, c, info, n, accs=(0, 1)):  # pylint: disable=too-many-arguments
    """The entry ``c`` from each state's header, by ``init``'s argument: init, then ``n`` calls."""
    for a in accs:
        calls = [("init", a)] + [("play", 0)] * n
        T.play(tmp_path / str(a), c, info["headers"], img, labels, calls)


def unrun_traps(info):
    """``[(pc, from)]`` of the ``unrun`` traps of ``info``."""
    return [(t["pc"], t["from"]) for t in info["trap_info"].values() if t["kind"] == "unrun"]


def objects_of(src, prefix):
    """``(labels, img, c, info)`` of ``src`` translated from both start states with their
    run facts."""
    labels, img, (c, _, info) = translated(prefix, src, {})
    return labels, img, c, info


def jump_traps(info):
    """The instructions of ``info``'s traps of a computed jump to a target no run took."""
    return [t["pc"] for t in info["trap_info"].values() if t["kind"] == "ind"]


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


VOLATILE = """
play:   LDA $C000
        STA $C010
        RTS
end:
"""


COUNTER = """
play:   INC lo
        BNE done
        INC hi
done:   RTS
lo:     .byte 0
hi:     .byte 0
end:
"""


JAM = """
play:   .byte $02
end:
"""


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


FILLER = "\n".join("        .byte " + ",".join(["$EA"] * 20) for _ in range(15))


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


def voice(k):
    """Voice ``k`` of :data:`VOICES`: counts its byte only where its flag is set."""
    return f"""v{k}:     LDA f{k}
        BEQ n{k}
i{k}:     INC $2{k}
n{k}:     LDA $2{k}
        STA $C00{k}
"""


VOICES = (
    "entry:\n"
    + "".join(voice(k) for k in range(3))
    + "        RTS\nf0:     .byte 1\nf1:     .byte 0\nf2:     .byte 0\nend:\n"
)


def counter(k):
    """Copy ``k`` of :data:`COUNTERS`: on its flag, a count stored into its own operand."""
    return (
        f"v{k}:     LDA f{k}\nb{k}:     BEQ o{k}\ni{k}:     INC o{k}+1\n"
        f"o{k}:     LDA #$00\n        STA $C00{k}\n"
    )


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


CLEARED = (
    "init:   LDA #$00\n"
    + "".join(f"        STA o{k}+1\n        STA w{k}\n" for k in range(3))
    + "        RTS\nplay:\n"
    + "".join(stepped(k) for k in range(3))
    + "        RTS\nf0:     .byte 1\nf1:     .byte 0\nf2:     .byte 0\n"
    + "".join(f"w{k}:     .byte 0\n" for k in range(3))
    + "end:\n"
)


def exits(k):
    """Copy ``k`` of :data:`EXITS` and its exit: the flag's set arm leaves by a store of its
    own, then runs into the next copy."""
    store, to = ("STX", "STY", "STA")[k], "done" if k == 2 else f"v{k + 1}"
    copy = f"v{k}:     LDA f{k}\nb{k}:     BNE x{k}\n        STA $C00{k}\n        JMP {to}\n"
    return copy, f"x{k}:     {store} $C01{k}\n        JMP {to}\n"


EXITS = (
    "init:   AND #$01\n        STA f1\n        STA f2\n        RTS\nplay:\n"
    + "".join(exits(k)[0] for k in range(3))
    + "done:   RTS\n"
    + "".join(exits(k)[1] for k in range(3))
    + "f0:     .byte 0\nf1:     .byte 0\nf2:     .byte 0\nend:\n"
)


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


POINTER_VOICES = "init:   RTS\n" + VOICES.replace("entry:", "play:")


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


WIDE = (
    FAR.replace("CPY #3", "CPY #140")
    .replace(
        "lo(t1),hi(t1),lo(t2),hi(t2),lo(t2),hi(t2),lo(t2+3),hi(t2+3)",
        "lo(t1),hi(t1),lo(t1+130),hi(t1+130),lo(t1),hi(t1),lo(t1+130),hi(t1+130)",
    )
    .replace("t1:     .byte 1,2,3,4,5,6\n", "t1:\n" + "        .byte 1,2,3,4,5,6,7,8,9,10\n" * 27)
)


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


JUMPERS = "init:   AND #$01\n" + T.carried_copies(3).replace("entry:  ", "        ", 1).replace(
    "v0:", "        RTS\nplay:\nv0:", 1
)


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


CALLED = SCRATCH.replace("        JSR sub\n", "        JSR sub\n" * 2)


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


PAIRS = (
    "init:   LDX #5\nil:     LDA ptrs,X\n        STA $20,X\n        DEX\n        BPL il\n"
    + "        RTS\nplay:\n"
    + "".join(pair_voice(k, f"v{k + 1}" if k < 2 else "done") for k in range(3))
    + "done:   RTS\n"
    + "ptrs:   .byte lo(dat),hi(dat),lo(dat),hi(dat),lo(dat),hi(dat)\n"
    + "dat:    .byte 1,2,3,$FF\nend:\n"
)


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


ONE_VOICE_STORE = patched_voices(
    COUNT_ALL, "        LDA #$55\n        STA c0+1,X", (0, 1, 0), COUNTS
)


MIXED_RECORDS = "".join(
    f"c{k}:     LD{r} #$0{k}\n        ST{r} $C00{k}\n        NOP\n        NOP\n"
    for k, r in enumerate("AXY")
)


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


PATCHED_CALL_ALONE = PATCHED_CALL_FIRST.replace("sj:     JSR $1000\n", "sj:     JMP go\ngo:\n")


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


STATE_TOO = """        LDA v0+1,X
        ADC t0,X
        STA v0+1,X
        LDA u0,X
        EOR #$1F
        STA u0,X
        STA $C020"""


STATE_AMONG_BYTES = STATE_TOO + "".join(f"\n        INC $200{k},X" for k in range(6)) + """
        LDY cnt
        INY
        TYA
        AND #$3F
        STA cnt
        TAY
        LDA $2000,Y
        STA $C021"""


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
    plays(tmp_path, img, labels, c, info, 8)


@pytest.mark.parametrize("source,cut", [(UNRUN, "cut"), (ARM, "join")], ids=["store", "branch"])
def test_code_no_run_reaches_is_a_deopt(prefix, tmp_path, source, cut):
    labels, img, (_, _, plain), (c, _, info) = both(prefix, source)
    assert not unrun_traps(plain)
    assert unrun_traps(info) == [(labels[cut], labels["br"])]
    plays(tmp_path, img, labels, c, info, 4)


def test_synthetic_unreachable_side(prefix, tmp_path):
    img, ents, kw, syn = synthesized(GATED)
    dead = {(s.branch, s.target) for s in syn.sides if s.outcome == "unreachable"}
    assert dead
    _, labels, _ = T.assemble(GATED)

    def from_layout(layout):
        assert layout is not None
        return syn

    outputs = []
    for i, synthetic in enumerate((None, syn, from_layout)):
        c, h, info = cgen.translate(
            img,
            ents,
            [T.W.IO],
            translation=cgen.Translation(**kw, synthetic=synthetic),
            output=cgen.Output(prefix=prefix, header="t.h"),
        )
        assert {(b, t) for b, t, _ in info["unreachable"]} == (dead if synthetic else set())
        assert bool(unrun_traps(info)) == (synthetic is None)
        assert ("lift.synthetic" in info["times"]) == (synthetic is from_layout)
        outputs.append(info)
        T.play(tmp_path / str(i), c, h, img, labels, [("init", 0)] + [("play", 0)] * 8)
    plain, joined, called = outputs
    assert plain["song_data"] == joined["song_data"]
    assert called["paths"] == joined["paths"]
    assert set(map(tuple, plain["paths"]["edges"])) <= set(map(tuple, joined["paths"]["edges"]))


@pytest.mark.parametrize(
    "src,n,synthetic",
    [
        pytest.param(WRAP, 12, False, id="WRAP"),
        pytest.param(STATES_SRC, 60, False, id="STATES_SRC"),
        pytest.param(WALK, 12, False, id="WALK"),
        pytest.param(SPANS, 12, False, id="SPANS"),
        pytest.param(SPLIT, 12, False, id="SPLIT"),
        pytest.param(FAR, 12, False, id="FAR"),
        pytest.param(WIDE, 300, False, id="WIDE"),
        pytest.param(TABLED, 300, False, id="TABLED"),
        pytest.param(POINTER_VOICES, 12, False, id="POINTER_VOICES"),
        pytest.param(EXITS, 12, False, id="EXITS"),
        pytest.param(JUMPERS, 12, False, id="JUMPERS"),
        pytest.param(JUMPS, 12, False, id="JUMPS"),
        pytest.param(THROUGH, 12, False, id="THROUGH"),
        pytest.param(WALKER, 12, False, id="WALKER"),
        pytest.param(CHAINED, 12, False, id="CHAINED"),
        pytest.param(RELOAD, 12, False, id="RELOAD"),
        pytest.param(SONG_BITS, 12, False, id="SONG_BITS"),
        pytest.param(SHARED, 12, False, id="SHARED"),
        pytest.param(TAILS, 12, False, id="TAILS"),
        pytest.param(CALLED, 12, False, id="CALLED"),
        pytest.param(SCRATCH, 12, False, id="SCRATCH"),
        pytest.param(LOCAL, 12, False, id="LOCAL"),
        pytest.param(CONSTANT, 12, False, id="CONSTANT"),
        pytest.param(INDEXED_CONSTANT, 12, False, id="INDEXED_CONSTANT"),
        pytest.param(PAIRS, 12, False, id="PAIRS"),
        pytest.param(RECORDS, 12, False, id="RECORDS"),
        pytest.param(PATCHED, 12, False, id="PATCHED"),
        pytest.param(OPERANDS, 12, False, id="OPERANDS"),
        pytest.param(POINTED, 12, False, id="POINTED"),
        pytest.param(RELOADED, 12, False, id="RELOADED"),
        pytest.param(HIGH, 12, False, id="HIGH"),
        pytest.param(BETWEEN, 12, False, id="BETWEEN"),
        pytest.param(PATCHED_STORE, 12, False, id="PATCHED_STORE"),
        pytest.param(PASSED, 12, False, id="PASSED"),
        pytest.param(WORDPTR, 12, False, id="WORDPTR"),
        pytest.param(CARRIES, 12, False, id="CARRIES"),
        pytest.param(ONE_VOICE_STORE, 12, False, id="ONE_VOICE_STORE"),
        pytest.param(LOADED_VOICES, 12, False, id="LOADED_VOICES"),
        pytest.param(TWO_OF_THREE_COPIES, 12, False, id="TWO_OF_THREE_COPIES"),
        pytest.param(ONE_VOICE_CALLED, 12, False, id="ONE_VOICE_CALLED"),
        pytest.param(PATCHED_CALL_FIRST, 12, False, id="PATCHED_CALL_FIRST"),
        pytest.param(PATCHED_CALL_ALONE, 12, False, id="PATCHED_CALL_ALONE"),
        pytest.param(OVERLAID_SIDE, 12, False, id="OVERLAID_SIDE"),
        pytest.param(OVERLAID_VECTOR, 12, False, id="OVERLAID_VECTOR"),
        pytest.param(PATCHED_VECTOR, 12, False, id="PATCHED_VECTOR"),
        pytest.param(CELL_BEFORE_ARRAY, 12, False, id="CELL_BEFORE_ARRAY"),
        pytest.param(SMALL, 12, False, id="SMALL"),
        pytest.param(COUNTERS, 12, False, id="COUNTERS"),
        pytest.param(far_counters(120), 12, False, id="far_counters(120)"),
        pytest.param(
            STEPPED.replace("first", "$FF"), 12, False, id='STEPPED.replace("first","$FF")'
        ),
        pytest.param(
            STEPPED.replace("first", "$00"), 12, False, id='STEPPED.replace("first","$00")'
        ),
        pytest.param(T.machine_src("zpy"), 12, False, id='T.machine_src("zpy")'),
        pytest.param(spaced_voices(SWEEP, (0, 1, 0)), 12, True, id="spaced_voices(SWEEP,(0,1,0))"),
        pytest.param(spaced_voices(SWEEP, (1, 0, 1)), 12, True, id="spaced_voices(SWEEP,(1,0,1))"),
        pytest.param(
            spaced_voices(STATE_TOO, (0, 0, 1)), 12, True, id="spaced_voices(STATE_TOO,(0,0,1))"
        ),
        pytest.param(
            spaced_voices(STATE_AMONG_BYTES, (1, 0, 1)),
            12,
            True,
            id="spaced_voices(STATE_AMONG_BYTES,(1,0,1))",
        ),
        pytest.param(FETCHED, 12, True, id="FETCHED"),
        pytest.param(
            spaced_voices(READ_BESIDE, (0, 1, 1)), 12, True, id="spaced_voices(READ_BESIDE,(0,1,1))"
        ),
        pytest.param(patched_copies(4), 12, True, id="patched_copies(4)"),
        pytest.param(patched_copies(0x120), 12, True, id="patched_copies(0x120)"),
        pytest.param(TABLE_OPERANDS, 12, True, id="TABLE_OPERANDS"),
        pytest.param(CLEARED, 12, True, id="CLEARED"),
    ],
)
def test_certified_replay(prefix, tmp_path, src, n, synthetic):
    labels, img, (c, _, info) = translated(prefix, src, {"synthetic": True} if synthetic else {})
    plays(tmp_path, img, labels, c, info, n)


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


@pytest.mark.parametrize(
    "source,entry", [(VOICES, "entry"), (OPERAND, "play")], ids=["voices", "operand"]
)
def test_synthetic_stores(prefix, tmp_path, source, entry):
    img, labels, loaded = T.assemble(source)
    facts = proof(img, labels, (entry,))
    syn = synth.synth([bytes(img)], labels[entry], [T.W.IO], facts, quiet=True)
    outcome = {s.branch: s.outcome for s in syn.sides}
    if entry == "entry":
        assert outcome == {labels[f"i{k}"] - 2: "closed" for k in range(3)}
        assert set(synth.unproven(facts, syn)) == {labels[f"i{k}"] for k in (1, 2)}
    else:
        assert outcome == {labels["br"]: "closed"}
        assert synth.unproven(facts, syn) == {labels["st"]: frozenset({labels["op"] + 1})}
    for use in (False, True):
        c, h, info = cgen.translate(
            img,
            [(labels[entry], entry)],
            [T.W.IO],
            translation=cgen.Translation(
                loaded=loaded, proof=facts, synthetic=syn if use else None
            ),
            output=cgen.Output(prefix=prefix, header="t.h"),
        )
        if entry == "play":
            assert unrun_traps(info) == [(labels["st"], labels["br"])]
        else:
            assert bool(unrun_traps(info)) != use
        T.play(tmp_path / str(use), c, h, img, labels, [(entry, 0)] * 12)

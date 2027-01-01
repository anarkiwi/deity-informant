"""Compile C99 translations and compare their I/O with reference execution."""

import _ctypes
import ctypes
import shutil

import pytest

import wholeprog_progs as W
import test_pointer_walks as TO
from test_pcode2mlir import OPS, UNARY, VALUES, op_function
from _common import locked
from deity_informant_evidence import provenance, trace
from deity_informant import NATIVE, cgen, wholeprog
from deity_informant.cgen import harness, mlir
from deity_informant.words import words

pytestmark = pytest.mark.skipif(
    not NATIVE or not shutil.which("gcc"), reason="requires native lift and gcc"
)


def entry_points(text, *types):
    """The functions of C ``text`` returning nothing and taking parameters of ``types``."""
    out = set()
    for line in text.splitlines():
        name, called, rest = line.removeprefix("void ").partition("(")
        given = [p.split()[0] for p in rest.partition(")")[0].split(", ") if p]
        if called and line.startswith("void ") and given == list(types):
            out.add(name)
    return out


@pytest.fixture(name="prefix", scope="session")
def fixture_prefix(tmp_path_factory):
    """The command prefix running ``mlir-opt``; skips without it or Docker."""
    with locked(tmp_path_factory):
        prefix = mlir.runner(build=True)
    if prefix is None:
        pytest.skip("needs mlir-opt or Docker")
    return prefix


def assemble(src, org=0x1000, patch=None):
    """``(image, labels, loaded range)`` of ``src`` at ``org``, ``patch`` bytes at labels."""
    img, labels = W.assemble(src, org)
    for label, data in (patch or {}).items():
        img[labels[label] : labels[label] + len(data)] = bytes(data)
    return img, labels, (org, labels["end"])


def starts(img, labels, entries, init=None, accs=None, **run):
    """``(entries, states, prologue)``: the ``(pc, name)`` of ``entries`` but ``init``'s, the
    start states the producer runs ``entries[init]`` for (each of ``accs``, default ``[0]``,
    on ``run``'s ``machine`` over its ``volatile``; none without ``init``) and their replay."""
    ents = [(labels[n], n) for n in entries]
    if init is None:
        return ents, (), None
    pc, name = ents.pop(init)
    volatile = list(run.get("volatile", [W.IO]))
    return ents, provenance.starts(img, pc, volatile, accs, run.get("machine")), name


def entry_calls(values, n=1):
    """``entry`` called with each ``A`` of ``values``, ``n`` times over."""
    return [("entry", a) for a in values] * n


def play(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    tmp_path, c, h, img, labels, calls, sensitive=(), trap=None
):
    """Compile ``c``/``h`` (or ``{acc: h}``, the init call's value's) in ``tmp_path`` (made if
    missing) and replay ``calls`` ``[(name, a)]`` against the reference; with ``trap``
    ``(n, k)`` exactly up to call ``n``, which traps with ``k``. The library is unloaded: its
    log counts against a worker's memory (``conftest.heap_limit``)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    if isinstance(h, dict):
        n, a = calls[0]
        h = h[a]
        assert n in entry_points(h, "void")
    noarg = entry_points(h, "void") | entry_points(c, "void")
    lib = compiled(tmp_path, c, h)
    pcs = {n: labels[n] for n, _ in calls}
    status = entry_points(c, "uint8_t", "uint8_t")
    try:
        return harness.replay(
            lib,
            img,
            pcs,
            calls,
            [W.IO],
            sensitive,
            trap=trap,
            noarg=noarg,
            status=status,
        )
    finally:
        _ctypes.dlclose(lib._handle)  # pylint: disable=protected-access


def body_of(c, name):
    """The text of entry ``name``'s function in ``c``."""
    start = c.index(f"void {name}(")
    end = c.find("\nvoid ", start)
    return c[start : end if end >= 0 else len(c)]


def compiled(tmp_path, c, h):
    """The library of ``c``/``h`` with the harness."""
    (tmp_path / "t.c").write_text(c)
    (tmp_path / "t.h").write_text(h)
    (tmp_path / "cgen.h").write_text(h)
    return harness.build(tmp_path / "t.c", tmp_path / "t.so")


def translate(
    prefix,
    img,
    labels,
    loaded,
    entries=("entry",),
    facts=None,
    sensitive=(),
    init=None,
    accs=None,
    acc=None,
):
    """Translate a program from its optional post-init states."""
    ents, states, name = starts(img, labels, entries, init, accs)
    c, h, info = cgen.translate(
        img,
        ents,
        [W.IO],
        sensitive,
        facts,
        translation=cgen.Translation(
            loaded=loaded, states=states, prologue=name, iterator=name is not None
        ),
        output=cgen.Output(prefix=prefix, header="t.h"),
    )
    return c, h if acc is None else info["headers"][acc], info


def check(prefix, tmp_path, src, calls, **kw):
    """Compare the compiled program's bus traffic with the interpreter."""
    img, labels, loaded = assemble(src)
    c, h, info = translate(prefix, img, labels, loaded, **kw)
    assert play(tmp_path, c, h, img, labels, calls, kw.get("sensitive", ())) == len(calls)
    return c, h, info


TABLES = """
entry:  AND #$03
        TAX
        CLC
        LDA acc
        ADC lo,X
        STA acc
        LDA acc+1
        ADC hi,X
        STA acc+1
        STA $C000
        LDA acc
        STA $C001
        RTS
lo:     .byte $34,$FF,$80,$01
hi:     .byte $12,$00,$7F,$FF
acc:    .byte 0,0
end:
"""


SUBS = """
entry:  AND #$07
        TAX
        JSR emit
        INX
        JSR emit
        JSR twice
        RTS
twice:  INX
        JSR emit
        DEX
emit:   LDA tab,X
        STA $C002
        STX $C003
        RTS
tab:    .byte 1,2,3,4,5,6,7,8,9,10,11,12
end:
"""


PTRS = """
entry:  AND #$01
        ASL A
        TAX
        LDA ptrs,X
        STA $FB
        LDA ptrs+1,X
        STA $FC
        LDY #$00
loop:   LDA ($FB),Y
        BEQ done
        STA $C010
        INY
        BNE loop
done:   RTS
ptrs:   .byte lo(s0),hi(s0),lo(s1),hi(s1)
s0:     .byte 1,2,3,0
s1:     .byte 9,8,0
end:
"""


DATAPTR = """
entry:  TAY
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        LDY #$00
loop:   LDA ($FB),Y
        BEQ done
        STA $C010
        TYA
        SEC
        ADC ($FB),Y
        TAY
        BCC loop
done:   RTS
plo:    .byte lo(p0),lo(p1),lo(p2)
phi:    .byte hi(p0),hi(p1),hi(p2)
p0:     .byte 1,9,2,8,7,0
p1:     .byte 3,1,2,3,0
p2:     .byte 0
end:
"""


RECORDS = """
plo:    .byte lo(p0),lo(p1)
phi:    .byte hi(p0),hi(p1)
p0:     .byte 1,9,2,8,7,0,3,1,2,3,0,0,0,0,0,0,0,0
p1:     .byte 0,5,1,4,2,6,0,0,0,0,0,0,0,0,0,0,0,0
end:
"""


STEP_CURSOR = """
init:   TAY
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        RTS
play:   LDY #$00
        LDA ($FB),Y
        AND #$03
        TAY
        LDA ($FB),Y
        STA $C010
        INY
        TYA
        CLC
        ADC $FB
        STA $FB
        BCC done
        INC $FC
done:   RTS
""" + RECORDS


STEPBACK = STEP_CURSOR.replace(
    """        INY
        TYA
        CLC
        ADC $FB
        STA $FB
        BCC done
        INC $FC""",
    """        LDA $FB
        SEC
        SBC #$01
        STA $FB
        BCS done
        DEC $FC""",
).replace("init:   TAY", "init:   TAY\n        INY")


UNSET = STEP_CURSOR.replace(
    """init:   TAY
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        RTS""",
    """init:   RTS""",
)


CELLS = """
init:   TAY
        LDA plo,Y
        STA ptr
        LDA phi,Y
        STA ptr+1
        RTS
play:   LDA ptr
        STA r0+1
        STA r1+1
        LDA ptr+1
        STA r0+2
        STA r1+2
r0:     LDA $FFFF
        AND #$03
        TAY
r1:     LDA $FFFF,Y
        STA $C010
        INY
        TYA
        CLC
        ADC ptr
        STA ptr
        BCC done
        INC ptr+1
done:   RTS
ptr:    .byte $FF,$FF
""" + RECORDS


ORDER = """
init:   LDA #$00
        STA pos
        RTS
play:   LDY pos
        LDX phi,Y
        BNE ok
        LDA back,Y
        TAY
        LDX phi,Y
ok:     STX $FC
        LDA plo,Y
        STA $FB
        INY
        STY pos
        LDY #$00
        LDA ($FB),Y
        STA $C010
        RTS
pos:    .byte 0
plo:    .byte lo(p0),lo(p1),lo(p0),0
phi:    .byte hi(p0),hi(p1),hi(p0),0
back:   .byte 0,0,0,1
p0:     .byte 7
p1:     .byte 9
end:
"""


ORDERBAD = ORDER.replace(
    "phi:    .byte hi(p0),hi(p1),hi(p0),0", "phi:    .byte hi(p0),hi(p1),0,0"
).replace("back:   .byte 0,0,0,1", "back:   .byte 0,0,3,2")


CURSOR = """
init:   LDA #$00
        STA cur
        LDA tab
        STA spd
        RTS
play:   LDX cur
        CPX #$05
        BNE ok
        LDA spd
        STA $C011
ok:     LDA tab,X
        STA $C010
        INX
        CPX #$03
        BNE s
        LDX #$00
s:      STX cur
        RTS
cur:    .byte 0
spd:    .byte 0
tab:    .byte 1,2,3
end:
"""


COUNTDOWN = """
init:   LDA #0
        STA pos
        LDA #3
        STA speed
        RTS
play:   DEC speed
        BNE wait
        LDA #3
        STA speed
        LDY pos
        LDA data,Y
        STA $C000
        INY
        CPY #16
        BCC keep
        LDY #0
keep:   STY pos
wait:   LDA speed
        CMP #$80
        BCC done
        LDA #$FF
        STA $C018
done:   RTS
pos:    .byte 0
speed:  .byte 0
data:   .byte 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16
end:
"""


ZPCLEAR = """
entry:  LDX #$00
        TXA
clr:    STA $20,X
        INX
        CPX #$10
        BNE clr
        LDX #$02
        LDA #lo(msg)
        STA $20,X
        LDA #hi(msg)
        STA $21,X
        LDY #$01
        LDA ($22),Y
        STA $C000
        RTS
msg:    .byte $11,$22
end:
"""


REGS = """
entry:  AND #$03
        JSR sub
        STX $C000
        STY $C001
        JSR sub
        STX $C002
        STY $C003
        RTS
sub:    TAX
        INX
        TXA
        TAY
        INY
        RTS
end:
"""


OOB = """
tab:    .byte 1,2,3
entry:  LDX idx
        LDA tab,X
        STA $C020
        INC idx
        RTS
idx:    .byte 0
end:
"""


STRIDED = """
entry:  LDX #14
loop:   LDA $3000,X
        CLC
        ADC $3001,X
        STA $3001,X
        STA $C000,X
        LDA $3140,X
        EOR #$5A
        STA $3140,X
        TXA
        SEC
        SBC #7
        TAX
        BPL loop
        RTS
end:
"""


STRIDED_CALLED = """
entry:  LDX #0
        JSR rec
        LDX #7
        JSR rec
        LDX #14
        JSR rec
        RTS
rec:    LDA $3000,X
        CLC
        ADC #3
        STA $3000,X
        STA $C000,X
        LDA $3001,X
        ADC $3000,X
        STA $3001,X
        RTS
end:
"""


STRIDED_ALIASED = STRIDED.replace(
    "entry:  LDX #14", "entry:  TAY\n        LDA $3000,Y\n        STA $C010\n        LDX #14"
)


SMCOP = """
entry:  AND #$01
        BEQ add
        LDA #$E9
        STA site
        BNE go
add:    LDA #$69
        STA site
go:     LDA #$10
        SEC
site:   ADC #$03
        STA $C001
        RTS
end:
"""


ILLEGAL = """
entry:  STA $FB
        .byte $A7,$FB
        STX $C030
        .byte $8F,$31,$C0
        .byte $CF,lo(cnt),hi(cnt)
        PHP
        PLA
        STA $C032
        .byte $EF,lo(cnt),hi(cnt)
        STA $C033
        .byte $0F,lo(cnt),hi(cnt)
        STA $C034
        .byte $6F,lo(cnt),hi(cnt)
        STA $C035
        LDA cnt
        STA $C036
        RTS
cnt:    .byte $5A
end:
"""


SENS = """
entry:  TAX
        LDA $C0F0,X
        STA $C010
        LDA $C000
        STA $C011
        RTS
end:
"""


LOHI = """
entry:  AND #$03
        TAY
        LDA tlo,Y
        STA ptr
        LDA thi,Y
        STA ptr+1
        JMP (ptr)
j0:     LDA msg
        STA $C050
        RTS
j1:     LDA msg+1
        STA $C051
        RTS
j2:     LDX msg+2
        STX $C052
        RTS
j3:     STY $C053
        RTS
tlo:    .byte lo(j0),lo(j1),lo(j2),lo(j3)
thi:    .byte hi(j0),hi(j1),hi(j2),hi(j3)
msg:    .byte $11,$22,$33
ptr:    .byte 0,0
end:
"""


PAGE0 = """
entry:  AND #$01
        BEQ zero
        LDA #lo(msg)
        STA $FB
        LDA #hi(msg)
        STA $FC
        LDY #$01
        BNE read
zero:   STA $FB
        STA $FC
        LDY #$FB
read:   LDA ($FB),Y
        STA $C000
        RTS
msg:    .byte $11,$22
end:
"""


PSTORE = """
entry:  CLC
        ADC #lo(buf)
        STA $FB
        LDA sel
        STA $FC
        LDY #$00
        LDA #$5A
        STA ($FB),Y
        LDA ($FB),Y
        STA $C000
        RTS
sel:    .byte hi(buf)
buf:    .byte 0,0,0,0
end:
"""


OPJMP = """
entry:  INC cnt
        AND #$03
        TAY
        LDA tlo,Y
        STA site+1
        LDA thi,Y
        STA site+2
site:   JMP j0
j0:     LDA cnt
        STA $C000
        RTS
j1:     STY $C001
        RTS
j2:     STX $C002
        RTS
j3:     LDA #$33
        STA $C003
        RTS
tlo:    .byte lo(j0),lo(j1),lo(j2),lo(j3)
thi:    .byte hi(j0),hi(j1),hi(j2),hi(j3)
cnt:    .byte 0
end:
"""


STRADDLE = """
entry:  AND #$01
        TAY
        LDA tlo,Y
        STA site+1
site:   JMP j0
j0:     LDA buf
        LDY #$00
        STA ($FB),Y
        STA $C000
        RTS
j1:     INC buf
        LDA buf
        STA $C001
        RTS
tlo:    .byte lo(j0),lo(j1)
buf:    .byte 7
end:
"""


RELOCATOR = """
entry:  CMP #$01
        BEQ play
        LDX #$00
rloop:  LDA rtab+1,X
        BEQ rdone
        STA $FC
        LDA rtab,X
        STA $FB
        LDY #$01
        LDA #lo(data)
        STA ($FB),Y
        INY
        LDA #hi(data)
        STA ($FB),Y
        INX
        INX
        BNE rloop
rdone:  RTS
play:   LDX #$01
p1:     LDA $FFFF,X
        STA $C000
p2:     LDA $FFFF
        STA $C001
        RTS
rtab:   .byte lo(p1),hi(p1),lo(p2),hi(p2),0,0
data:   .byte $11,$22
end:
"""


BRTAB = """
entry:  AND #$03
        TAY
        LDA offs,Y
        STA br+1
        CLC
br:     BCC br+2
        LDA #$10
        STA $C000
        LDA #$11
        STA $C001
        LDA #$12
        STA $C002
        RTS
offs:   .byte 0,5,10,10
end:
"""


VOICES = """
entry:  AND #$03
        STA $10
        STA $11
        STA $12
v0:     DEC $13
        BPL n0
        LDA #$02
        STA $13
        INC c0+1
n0:     LDA $20
        CLC
c0:     ADC #$00
        STA $C000
        STA $20
        JMP v1
v1:     DEC $14
        BPL n1
        LDA #$02
        STA $14
        INC c1+1
n1:     LDA $21
        CLC
c1:     ADC #$00
        STA $C007
        STA $21
        JMP v2
v2:     DEC $15
        BPL n2
        LDA #$02
        STA $15
        INC c2+1
n2:     LDA $22
        CLC
c2:     ADC #$00
        STA $C00E
        STA $22
        RTS
end:
"""


TWIN = """
entry:  AND #$01
        BEQ b
        JSR v1
        JSR v1
        RTS
b:      JSR v2
        JSR v2
        RTS
v1:     LDX #$00
l1:     LDA tab,X
        STA $C000
        INX
        CPX #$04
        BNE l1
        RTS
v2:     LDX #$00
l2:     LDA tab,X
        STA $C000
        INX
        CPX #$04
        BNE l2
        RTS
tab:    .byte 1,2,3,4
end:
"""


CMDFX = """
entry:  STA arg
        STA vars+2
        EOR #$01
        STA vars+5
        LDX #$00
        JSR chan
        LDX #$03
chan:   LDY vars+2,X
        LDA t0tbl,Y
        STA t0+1
        LDY vars,X
t0:     JSR t0a
        LDY vars,X
        LDA fxtbl,Y
        STA fx+1
fx:     JMP fxa
t0a:    LDA arg
        STA vars+1,X
        LDA vars+2,X
        STA vars,X
        RTS
t0b:    LDA #$00
        STA vars,X
        RTS
fxa:    LDA #$11
        STA $C000,X
        RTS
fxb:    LDA #$22
        STA $C000,X
        RTS
stray:  RTS
t0tbl:  .byte lo(t0a),lo(t0a),lo(t0b),lo(t0b)
fxtbl:  .byte lo(fxa),lo(fxb),lo(stray),lo(stray)
vars:   .byte 0,0,0,0,0,0
arg:    .byte 0
end:
"""


STACKOP = """
entry:  LDA site
        PHA
        LDA #$60
        STA site
        JSR site
        PLA
        STA site
        JSR site
        RTS
site:   LDA #$11
        STA $C000
        RTS
end:
"""


CLEAR = """
entry:  CMP #$01
        BEQ clear
        INC ops+1
ops:    LDA #$11
        STA $C060
        LDA #$22
        STA $C061
        LDA #$33
        STA $C062
        RTS
clear:  LDX #$0A
loop:   LDA #$00
        STA ops+1,X
        TXA
        SEC
        SBC #$05
        TAX
        BPL loop
        RTS
end:
"""


FLIP = """
entry:  CMP #$02
        BCS run
        LSR A
        LDA #$69
        BCC fill
        LDA #$E9
fill:   LDX #$05
set:    STA ops,X
        DEX
        DEX
        DEX
        DEX
        DEX
        BPL set
        RTS
run:    LDA #$10
        SEC
ops:    ADC #$03
        STA $C060
        ADC #$04
        STA $C061
        RTS
end:
"""


RELOC = """
entry:  AND #$03
        TAX
        LDA #lo(tab)
        STA $FB
        LDA #hi(tab)
        STA $FC
        LDA #lo(tab)
        STA op+1
        LDA #hi(tab)
        STA op+2
op:     LDA $FFFF,X
        STA $C050
        TXA
        TAY
        LDA ($FB),Y
        JSR emit
        LDA ptrs,X
        STA $FD
        LDA ptrs+1,X
        STA $FE
deref:  LDA ($FD),Y
        JSR emit
        RTS
emit:   CLC
        ADC tab,X
        STA $C051
        RTS
tab:    .byte 3,1,4,1,5,9,2,6
ptrs:   .byte lo(tab),hi(tab),lo(tab+2),hi(tab+2),lo(tab+4),hi(tab+4),lo(tab+5),hi(tab+5)
end:
"""


TAIL2 = """
entry:  AND #$01
        BEQ a0
        LDX #$05
        STX $C010
        JMP tail
a0:     LDX #$01
        STA $C011
tail:   STX $C000
        LDA tab,X
        STA $C001
        RTS
tab:    .byte 1,2,3,4,5,6,7,8
end:
"""


TAIL3 = """
entry:  AND #$03
        BEQ a0
        CMP #$01
        BEQ a1
        LDX #$05
        JMP tail
a0:     LDX #$01
        JMP tail
a1:     LDX #$02
tail:   STX $C000
        LDA tab,X
        STA $C001
        RTS
tab:    .byte 1,2,3,4,5,6,7,8
end:
"""


EXITS = """
entry:  AND #$03
        TAX
outer:  LDY #$00
        CPX #$02
        BEQ found
inner:  LDA tab,Y
        BEQ none
        CMP marks,X
        BEQ found
        INY
        CPY #$04
        BNE inner
none:   LDA #$00
        STA $C000,X
        JMP next
found:  TYA
        STA $C004,X
next:   DEX
        BPL outer
        RTS
tab:    .byte 3,1,2,0
marks:  .byte 1,2,9,3
end:
"""


NESTED_LATCH = """
entry:  LDX #$0E
outer:  JSR sub
latch:  TXA
        SEC
        SBC #$07
        TAX
        BPL outer
        RTS
sub:    LDY #$03
inner:  INC $20,X
        DEY
        BPL inner
        LDA $20,X
        STA $C000,X
        LDA $21,X
        AND #$40
        BEQ skip
        INC $22,X
skip:   LDY #$02
again:  INC $21,X
        DEY
        BPL again
        LDA $21,X
        BPL done
        INC $22,X
done:   RTS
end:
"""


IRRED = """
entry:  LDX #$05
        AND #$01
        BEQ b
a:      STX $C000
        DEX
        BEQ done
b:      STX $C001
        DEX
        BNE a
done:   RTS
end:
"""


CHAIN = """
entry:  CMP #$01
        BEQ c1
        CMP #$02
        BEQ c2
        CMP #$05
        BEQ c3
        STA $C000
        RTS
c1:     LDX #$11
        STX $C001
        RTS
c2:     LDX #$22
        STX $C002
        RTS
c3:     LDX #$33
        STX $C003
        RTS
end:
"""


CHAIN_TAIL = """
entry:  LDX sel
        CMP #$01
        BEQ c1
        CMP #$02
        BEQ c2
        CMP #$05
        BEQ c3
        STA $C000
        LDY flag
        BEQ test
        STY $C005
test:   CPX cur
        BNE out
        STX $C004
out:    RTS
c1:     STX cur
        STA flag
        RTS
c2:     INC sel
        RTS
c3:     LDX #$33
        STX $C003
        RTS
sel:    .byte 0
cur:    .byte 1
flag:   .byte 0
end:
"""


SHARED = """
entry:  AND #$03
        BEQ e1
        JSR p1
        RTS
e1:     JSR p2
        RTS
p1:     LDX #$01
        JMP shared
p2:     LDX #$02
shared: CMP #$01
        BEQ join
        PHA
        STX $C000
        PLA
        STA $C003
join:   STA $C001
        STX $C002
        RTS
end:
"""


FXSHARE = """
entry:  AND #$03
        TAY
        JSR fx1
        JSR fx2
        TYA
        EOR #$01
        TAY
        JSR fx1
        JSR fx2
        RTS
fx1:    LDX #$00
        LDA tlo,Y
        STA ptr
        LDA thi,Y
        STA ptr+1
dispatch: JMP (ptr)
fx2:    LDX #$01
        STX $C010
        LDA tlo,Y
        STA ptr
        LDA thi,Y
        STA ptr+1
        JMP (ptr)
h0:     LDA #$10
        JMP t1
h1:     LDA #$11
t1:     STA $C000,X
        RTS
h2:     LDA #$12
        JMP t2
h3:     LDA #$13
t2:     STA $C004,X
        RTS
tlo:    .byte lo(h0),lo(h1),lo(h2),lo(h3)
thi:    .byte hi(h0),hi(h1),hi(h2),hi(h3)
ptr:    .byte 0,0
end:
"""


OPSHARE = """
entry:  CMP #$04
        BCS call
        TAY
        LDA tlo,Y
        STA s1+1
        RTS
call:   AND #$01
        BEQ jump
s1:     JSR h0
        STA $C000
        RTS
jump:   LDA #$20
        JSR other
        JMP other
other:  STA $C003
        JMP h2
h0:     LDA #$10
        STA $C001
        RTS
h1:     LDA #$11
        RTS
h2:     STA $C002
        RTS
tlo:    .byte lo(h0),lo(h1),lo(h2),lo(h0)
end:
"""


BRKVEC = """
entry:  CMP #$80
        BCS play
        LDA #lo(handler)
        STA $FFFE
        LDA #hi(handler)
        STA $FFFF
        RTS
play:   AND #$03
        TAX
brk:    BRK
        .byte $EA
        STX $C000
        RTS
handler: LDA cnt
        CLC
        ADC #$01
        STA cnt
        STA $C001
        RTI
cnt:    .byte 0
end:
"""


BRK2 = BRKVEC.replace(
    """        STX $C000
        RTS
handler:""",
    """        STX $C000
brk2:   BRK
        .byte $EA
        STX $C003
        RTS
handler:""",
)


INLINE = """
entry:  JSR arg
        .byte $11
        STA $C000
        JSR arg
        .byte $22
        STA $C001
        RTS
arg:    PLA
        STA $F0
        PLA
        STA $F1
        LDY #$01
        LDA ($F0),Y
        TAX
        LDA $F0
        CLC
        ADC #$01
        TAY
        LDA $F1
        ADC #$00
        PHA
        TYA
        PHA
        TXA
        RTS
end:
"""


UNWIND = """
entry:  AND #$01
        TAX
        JSR voice
        INX
        JSR voice
        RTS
voice:  STX keep
        TSX
        STX save
        LDX keep
        JSR deep
after:  STX $C001
        RTS
deep:   JSR deeper
        RTS
deeper: STX $C000
        LDX save
        TXS
        LDX keep
        JMP after
keep:   .byte 0
save:   .byte 0
end:
"""


SHORT = """
entry:  AND #$03
        TAX
        LDA flags,X
        AND #$01
        BEQ skip
        LDA count,X
        BEQ skip
        DEC count,X
        STX $C000
skip:   CPX #$02
        BEQ last
        CPX #$03
        BNE out
last:   STX $C001
out:    RTS
flags:  .byte 1,0,1,1
count:  .byte 2,2,0,1
end:
"""


EFFECT = """
entry:  AND #$03
        TAX
        LDA count,X
        BEQ do
        DEC count,X
        BNE skip
do:     STX $C000
skip:   STX $C001
        RTS
count:  .byte 0,1,2,3
end:
"""


BORROW = """
entry:  AND #$03
        TAX
again:  SEC
        LDA low,X
        SBC step,X
        BCS done
        DEC high,X
        BEQ again
done:   STA low,X
        LDA high,X
        STA $C000
        RTS
low:    .byte 0,1,2,3
step:   .byte 2,2,2,2
high:   .byte 1,2,3,0
end:
"""


TRIPLED = """
entry:  LDX kind
        CPX #$F9
        BNE out
        SBC #$01
        STA val
        ADC val
        ADC val
        SBC #$01
        STA $C000
out:    RTS
kind:   .byte $F9
val:    .byte 0
end:
"""


SWEEP = """
entry:  AND #$01
        STA dir+1
dir:    LDA #$00
        BNE up
down:   DEC val
        LDA val
        CMP #$03
        BCS out
        INC dir+1
up:     INC val
        LDA val
        CMP #$08
        BCC out
        DEC dir+1
        JMP down
out:    LDA val
        STA $C000
        RTS
val:    .byte 5
end:
"""


CASES = """
entry:  AND #$03
        TAX
        LDA tlo,X
        STA $F0
        LDA thi,X
        STA $F1
        JMP ($00F0)
h0:     LDA #$01
        JMP join
h1:     LDA #$02
        JMP join
h2:     LDA #$03
        STA $C002
h3:     LDA #$04
join:   STA $C000
        STA $C001
        RTS
tlo:    .byte lo(h0),lo(h1),lo(h2),lo(h3)
thi:    .byte hi(h0),hi(h1),hi(h2),hi(h3)
end:
"""


CMP3 = """
entry:  CMP #$0F
        BEQ eq
        BCC lt
        BCS ge
eq:     LDX #$01
        STX $C000
        RTS
lt:     STA $C001
        RTS
ge:     STA $C002
        RTS
end:
"""


CONSTS = """
entry:  AND #$03
        STA $13
v0:     LDA $20
        CLC
        ADC #$05
        STA $20
        STA $C000
        JMP v1
v1:     LDA $21
        CLC
        ADC #$01
        STA $21
        STA $C007
        JMP v2
v2:     LDA $22
        CLC
        ADC #$09
        STA $22
        STA $C00E
        RTS
end:
"""


FIELDS = """
entry:  LDX #$0E
loop:   JSR voice
        TXA
        SEC
        SBC #$07
        TAX
        BPL loop
        RTS
voice:  LDA $70,X
        AND #$10
        BEQ s0
        LDA $10,X
        CLC
        ADC #$03
        STA $10,X
s0:     LDY #$01
s1:     LDA $30,X
        CLC
        ADC #$01
        STA $30,X
        DEY
        BPL s1
        LDA $50,X
        CLC
        ADC #$2B
        STA $50,X
        STA $C000,X
        RTS
end:
"""


KEEPS = """
entry:  AND #$03
        TAX
        LDY #$05
        JSR sub
        JSR idle
        STA $C000
        STX $C001
        STY $C002
        LDY #$07
        JSR idle
        JSR sub
        STA $C003
        STY $C004
        RTS
sub:    INC $10,X
        LDA $10,X
        RTS
idle:   RTS
end:
"""


DATAWALK = """
entry:  AND #$03
        TAY
        LDX #$00
r:      LDA recs+1,X
        BEQ done
        STA $FC
        LDA recs,X
        STA $FB
        LDA ($FB),Y
        CLC
        ADC #$01
        STA ($FB),Y
        STA $C000
        INX
        INX
        BNE r
done:   RTS
recs:   .byte lo(q0), hi(q0), lo(q1), hi(q1), 0, 0
q0:     .byte 1,2,3,4
q1:     .byte 5,6,7,8
end:
"""


ADD16 = """
entry:  AND #$0F
        CLC
        ADC $20
        STA $20
        STA $C000
        LDA $21
        ADC $22
        STA $21
        STA $C001
        RTS
end:
"""


INITREL = """
init:   STA choice
        LDX #$00
r:      LDA ptrs,X
        STA $FB
        LDA ptrs+1,X
        STA $FC
        LDY #$01
        LDA rel,X
        CLC
        ADC base
        STA ($FB),Y
        INY
        LDA rel+1,X
        ADC base+1
        STA ($FB),Y
        INX
        INX
        CPX #$04
        BNE r
done:   LDA choice
        STA $C002
        RTS
play:   AND #$03
        TAY
o0:     LDA $FFFF,Y
        STA $C000
        INC rel
o1:     STA $FFFF
        LDA choice
        STA $C001
        RTS
choice: .byte 0
base:   .byte lo(tab), hi(tab)
ptrs:   .byte lo(o0), hi(o0), lo(o1), hi(o1)
rel:    .byte 0, 0, 4, 0
tab:    .byte 1,2,3,4
state:  .byte 0
end:
"""


INITA = """
init:   LDX #$5A
        STX flag
bysong: AND #$03
        CLC
        ADC #lo(tab)
        STA o0+1
        LDA #hi(tab)
        ADC #$00
        STA o0+2
        RTS
play:   AND #$03
        TAY
o0:     LDA $FFFF,Y
        STA $C000
        LDA flag
        STA $C001
        RTS
flag:   .byte 0
tab:    .byte 1,2,3,4,5,6,7,8
end:
"""


WRAP = """
entry:  AND #$0F
        ORA #$70
        TAX
        LDA #$5A
        STA $90,X
        TXA
        AND #$0F
        ORA #$10
        TAY
        LDA #$A5
        STA $FFF0,Y
        LDA $90,X
        STA $C000
        LDA $FFF0,Y
        STA $C001
        RTS
end:
"""


WITH_INIT = {"entries": ("init", "play"), "init": 0}


PTRS_WRITTEN = PTRS.replace(
    "        INY\n        BNE loop", "        STA s1\n        INY\n        BNE loop"
)


COUNTWRAP = COUNTDOWN.replace(
    """wait
        LDA #3""",
    """wait
        LDA #0""",
)


COUNTPAST = COUNTDOWN.replace("CPY #16", "CPY #17")


PUSHIF = """
stack:  .byte 0,0,0
entry:  LSR A
        BCC out
        LDX depth
        STA stack,X
        CMP #$7F
        BNE out
        INC depth
out:    LDA stack
        STA $C010
        RTS
depth:  .byte 0
end:
"""


OPFLAGS = """
init:   LDA #$A9
        STA gate
        LDA #$69
        STA dir
        LDA #0
        STA val
        RTS
play:   LDA val
        CLC
dir:    ADC #1
        STA val
        STA $C001
        CMP #$0F
        BNE notop
        LDA #$E9
        STA dir
notop:  LDA val
        BNE notbot
        LDA #$69
        STA dir
notbot: LDA gate
        EOR #$C9
        STA gate
gate:   LDA #$07
        STA $C000
        RTS
val:    .byte 0
end:
"""


DATAOP = """
init:   TAY
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        RTS
play:   LDY #0
        LDA ($FB),Y
        STA dir
        LDA #3
        CLC
dir:    ADC #1
        STA $C001
        RTS
plo:    .byte lo(s0),lo(s1)
phi:    .byte hi(s0),hi(s1)
s0:     .byte $69
s1:     .byte $E9
end:
"""


TOGGLED = """
init:   LDA #0
        STA n
        RTS
play:   LDA n
        CLC
one:    ADC #1
        CLC
two:    ADC #2
        STA n
        STA $C000
        CMP #9
        BCC done
        LDA one
        EOR #$80
        STA one
        STA two
done:   RTS
n:      .byte 0
end:
"""


FARCOPY = (
    "entry:  AND #$03\n        STA $13\n        STA $14\n"
    + "".join(
        f"v{k}:     LDX $13\n        LDA $14\n        STA d{k}\n        LDA d{k},X\n"
        f"        STA $C00{k}\n        JMP v{k + 1}\nd{k}:     .byte 0,1,2,3\n"
        f"p{k}:     .byte " + ",".join(["0"] * 0x100) + "\n"
        for k in range(3)
    )
    + "v3:     RTS\nend:\n"
)


VOICEBYTE = (
    """
entry:  LDX #0
voice:  LDA $C000,X
        BEQ keep
        AND #$0F
        STA state,X
keep:   LDY state,X
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        LDY #0
        LDA ($FB),Y
        STA $C010,X
        TXA
        CLC
        ADC #7
        TAX
        CPX #21
        BNE voice
        LDA next
        STA $C020
        RTS
state:  .byte """
    + ", ".join(["0"] * 15)
    + """
plo:    .byte """
    + ", ".join(f"lo(next+{i})" for i in range(16))
    + """
phi:    .byte """
    + ", ".join(f"hi(next+{i})" for i in range(16))
    + """
next:   .byte """
    + ", ".join(str(i * 5) for i in range(16))
    + """
end:
"""
)


ANYPTR = """
entry:  STA $FC
        LDA #$00
        STA $FB
        LDA #$5A
        STA $2000
        LDY #$00
        LDA ($FB),Y
        STA $C000
        RTS
end:
"""


TWOEXITS = """
entry:  TAX
        LDY #$00
loop:   LDA tab,X
        BEQ done
        LDY tab+1,X
        INX
        INX
        BNE loop
done:   STY $C000
        RTS
tab:    .byte 1,2,3,4,0,0
end:
"""


FLAG_CMP = """
entry:  AND #$03
        CMP #$02
        BCC low
        SBC #$01
        STA $C000
        RTS
low:    STA $C001
        RTS
end:
"""


FLAG_ADC = """
entry:  AND #$0F
        CLC
        ADC #$10
        STA $C000
        LDA #$20
        ADC #$00
        STA $C001
        RTS
end:
"""


FLAG_ASL = """
entry:  TAX
        BPL done
        ASL A
        STA $C000
        TXA
        SBC #$01
        STA $C001
done:   RTS
end:
"""


FLAG_LEFT = """
entry:  AND #$0F
        CLC
        ADC #$F8
        STA $C000
        LDA #$20
        SBC #$00
        STA $C001
        RTS
end:
"""


CALL_KEEPS = """
entry:  TAX
        CPX #$06
        BCS skip
        JSR sub
skip:   STX $C000
        RTS
sub:    LDA #$01
        STA $C001
        RTS
end:
"""


GUARD = """
entry:  AND #$03
        BEQ done
        STA $C000
        CMP #$02
        BNE skip
        STA $C001
skip:   STA $C002
done:   RTS
end:
"""


NOTES = """
entry:  LDX #2
voice:  DEC left,X
        BPL next
again:  LDY place,X
        INC place,X
        LDA song,Y
        CMP #$FF
        BNE got
        LDA #0
        STA place,X
        BEQ again
got:    STA left,X
next:   STA $C000
        DEX
        BPL voice
        RTS
song:   .byte 1,2,1,$FF
left:   .byte 1,2,3
place:  .byte 0,1,2
end:
"""


LOHIFALL = LOHI.replace(
    """        RTS
j1:""",
    """j3:     STY $C053
        RTS
j1:""",
).replace(
    """j3:     STY $C053
        RTS
tlo:""",
    "tlo:",
)


BRCALC = """
entry:  AND #$03
        ASL A
        ASL A
        STA br+1
        CLC
br:     BCC br+2
        STA $C000
        RTS
        STA $C001
        RTS
        STA $C002
        RTS
        STA $C003
        RTS
end:
"""


CALLED = """
entry:  AND #$03
        TAX
        LDA tlo,X
        STA ptr
        LDA thi,X
        STA ptr+1
        LDX #$00
        JSR sub
        STA $C000
        JSR sub
        STA $C001
        RTS
sub:    JMP (ptr)
j0:     STX $C050
        RTS
j1:     LDA #$11
        RTS
j2:     LDA $C052
        RTS
j3:     STX $C053
        RTS
tlo:    .byte lo(j0),lo(j1),lo(j2),lo(j3)
thi:    .byte hi(j0),hi(j1),hi(j2),hi(j3)
ptr:    .byte 0,0
end:
"""


RECURSIVE = (
    CALLED.replace(
        "        JSR sub\n",
        "        LDA #$01\n        STA depth\n        JSR sub\n",
    )
    .replace(
        "sub:    JMP (ptr)\n",
        "sub:    LDA depth\n        BEQ go\n        DEC depth\n        JSR sub\n"
        "go:     JMP (ptr)\n",
    )
    .replace("ptr:    .byte 0,0\n", "ptr:    .byte 0,0\ndepth:  .byte 0\n")
)


RERUN = """
entry:  AND #$03
        TAX
        LDA tlo,X
        STA ptr
        LDA thi,X
        STA ptr+1
        JSR clr
        JSR sub
        STA $C000
        RTS
clr:    LDX #$00
        RTS
sub:    JMP (ptr)
j0:     STX $C050
        RTS
j1:     LDA #$11
        RTS
j2:     LDA $C052
        RTS
j3:     JSR clr
        STX $C053
        RTS
tlo:    .byte lo(j0),lo(j1),lo(j2),lo(j3)
thi:    .byte hi(j0),hi(j1),hi(j2),hi(j3)
ptr:    .byte 0,0
end:
"""


PATCHED = """
entry:  CMP #$80
        BCC op
        INC op+1
op:     LDA #$10
        STA $C000
        RTS
end:
"""


BOUND = """
entry:  CMP #$04
        BCC run
        AND #$03
        CLC
        ADC #$01
        STA lim+1
        RTS
run:    LDX #$00
loop:   TXA
        STA $C000
        INX
lim:    CPX #$02
        BCC loop
        RTS
end:
"""


STEP = """
entry:  LDX #$0E
bump:   INC c0+1,X
        TXA
        SEC
        SBC #$07
        TAX
        BPL bump
c0:     LDA #$01
        STA $C000
        NOP
        NOP
c1:     LDA #$02
        STA $C001
        NOP
        NOP
c2:     LDA #$03
        STA $C002
        NOP
        NOP
        RTS
end:
"""


SWAPLOOP = """
entry:  LDX $C001
        LDY #$04
        STY cnt
loop:   STA $C002
        STX $C003
        PHA
        TXA
        TAY
        PLA
        CLC
        ADC #$01
        TAX
        TYA
        DEC cnt
        BNE loop
        RTS
cnt:    .byte 0
end:
"""


SHAREDOUT = """
init:   STA choice
        RTS
play:   JSR out
        RTS
poke:   INC choice
        JSR out
        RTS
out:    LDA choice
        STA $C000
        RTS
choice: .byte 0
end:
"""


BRKFLAGS = """
entry:  CMP #$80
        BCS play
        LDA #lo(handler)
        STA $FFFE
        LDA #hi(handler)
        STA $FFFF
        RTS
play:   AND #$03
        CMP #$02
        TAX
        BRK
        .byte $EA
        BCS big
        STX $C000
        RTS
big:    STX $C002
        RTS
handler: FRAME
        LDA cnt
        CLC
        ADC #$01
        STA cnt
        STA $C001
        RTI
cnt:    .byte 0
end:
"""


STATUS_FROM_BYTE = """
entry:  ORA #$01
        PHA
        AND #$02
        TAX
        BEQ skip
        INX
skip:   STX $C003
        PLP
        BCS one
        LDA #$00
        STA $C001
        RTS
one:    LDA #$01
        STA $C001
        RTS
end:
"""


STATUS_DECIMAL = """
entry:  CMP #$80
        BCC bin
        SED
bin:    PHP
        CLD
        LDX #$00
        AND #$0F
        BEQ zero
        INX
zero:   STX $C003
        PLP
        CLC
        ADC #$19
        STA $C001
        CLD
        RTS
end:
"""


STATUS_READ = """
entry:  CMP #$40
        PHP
        TSX
        LDA $0101,X
        STA $C001
        AND #$03
        BEQ zero
        STA $C002
zero:   PLP
        LDA #$00
        ROL A
        STA $C003
        RTS
end:
"""


STOPPER = """
init:   LDA #$2C
        STA op
        LDA #$00
        STA n
        RTS
play:   INC n
op:     BIT n
        LDA n
        STA $C010
        CMP #$03
        BNE done
        LDA #$60
        STA op
done:   RTS
n:      .byte 0
end:
"""


UNPACK = """
init:   TAX
        LDY #$00
copy:   LDA recs,Y
        STA $3000,Y
        INY
        CPY #$08
        BNE copy
        LDA vlo,X
        STA $FB
        LDA vhi,X
        STA $FC
        LDA von,X
        STA on
        RTS
play:
lv:     LDA #$00
        STA $C001
        LDA on
        BEQ idle
        LDY #$00
read:   LDA ($FB),Y
        STA $C000
        STA lv+1
idle:   RTS
vlo:    .byte $00,$00
vhi:    .byte $30,$00
von:    .byte 1,0
on:     .byte 0
recs:   .byte 9,8,7,6,5,4,3,2
end:
"""


ORIGIN = """
init:   LDA #lo(recs)
        STA $FD
        LDA #hi(recs)
        STA $FE
        RTS
play:   AND #$01
        TAY
lv:     LDA #$00
        STA $C001
        LDA offlo,Y
        CLC
        ADC $FD
        STA $FB
        LDA offhi,Y
        ADC $FE
        STA $FC
        LDY #$00
read:   LDA ($FB),Y
        STA $C000
        STA lv+1
        RTS
offlo:  .byte 0,5
offhi:  .byte 0,0
recs:   .byte 9,8,7,6,5,4,3,2
end:
"""


INDXREC = """
init:   LDA #lo(rec)
        STA $40
        LDA #hi(rec)
        STA $41
        LDA #lo(rec+7)
        STA $47
        LDA #hi(rec+7)
        STA $48
        LDA #lo(rec+14)
        STA $4E
        LDA #hi(rec+14)
        STA $4F
        RTS
play:   LDX #14
pl:     JSR voice
        TXA
        SEC
        SBC #7
        TAX
        BPL pl
        RTS
voice:  LDA ($40,X)
        CLC
        ADC #$22
        STA ($40,X)
        STA $C000,X
        RTS
rec:    .byte 1,0,0,0,0,0,0,2,0,0,0,0,0,0,3
end:
"""


INDXREC_SITES = INDXREC.replace(
    """play:   LDX #14
pl:     JSR voice
        TXA
        SEC
        SBC #7
        TAX
        BPL pl
        RTS""",
    """play:   LDX #14
        JSR voice
        LDX #7
        JSR voice
        LDX #0
        JSR voice
        RTS""",
)


MACHINE = """
init:   LDA #$00
        STA pat
        STA pos
        RTS
play:   LDY pat
{set}
        BEQ wrap
        STA $C000
        INC pos
        RTS
wrap:   STA pos
        LDY pat
        LDA nxt,Y
        STA pat
        RTS
pat:    .byte 0
pos:    .byte 0
plo:    .byte lo(p0), lo(p1), {lo2}
phi:    .byte hi(p0), hi(p1), {hi2}
nxt:    .byte 1, 2, 0
p0:     .byte 1, 2, 3, 0
p1:     .byte 4, 5, 0
p2:     .byte {p2}
end:
"""


MODES = {
    "zpy": """        LDA plo,Y
        STA $FB
        LDA {hi},Y
        STA $FC
        LDY pos
rd:     LDA ($FB),Y""",
    "smc": """        LDA plo,Y
        STA rd+1
        LDA {hi},Y
        STA rd+2
        LDY pos
rd:     LDA $FFFF,Y""",
}


ZPX = """
init:   LDA #$00
        STA pos
        RTS
play:   LDY pos
        LDA rlo,Y
        STA $FB
        LDA rhi,Y
        BEQ wrap
        STA $FC
        LDX #$00
rd:     LDA ($FB,X)
        STA $C000
        INC pos
        RTS
wrap:   STA pos
        RTS
pos:    .byte 0
rlo:    .byte lo(d0), lo(d1), lo(d2), lo(d1){t}
rhi:    .byte hi(d0), hi(d1), hi(d2), hi(d1){t}
d0:     .byte 1
d1:     .byte 2
d2:     .byte 3
end:
"""


def machine_src(mode, p2="6, 7, 8, 9, 0", hi2="hi(p2)", lo2="lo(p2)", hi="phi"):
    """:data:`MACHINE` reading through ``mode`` (:data:`MODES`, or ``zpx``: :data:`ZPX`)."""
    if mode == "zpx":
        return ZPX.format(t=", 0" if p2.endswith("0") else "")
    return MACHINE.format(set=MODES[mode].format(hi=hi), p2=p2, lo2=lo2, hi2=hi2)


CELLSUM = """
init:   LDA #0
        STA pos
        RTS
play:   LDX pos
        LDA ordlo,X
        CLC
        ADC base
        STA rd+1
        LDA ordhi,X
        ADC base+1
        STA rd+2
        LDY #2
rd:     LDA $FFFF,Y
        STA $C000
        BEQ rest
        INC pos
        RTS
rest:   LDA #0
        STA pos
        RTS
pos:    .byte 0
base:   .byte lo(i0),hi(i0)
ordlo:  .byte 0,3,6
ordhi:  .byte 0,0,0
i0:     .byte 1,2,3
i1:     .byte 4,5,6
i2:     .byte 0,0,0
end:
"""


DATABLOCK = """
init:   LDX #2
        LDA #0
iloop:  STA cur,X
        DEX
        BPL iloop
        RTS
play:   LDX #2
vloop:  LDA ordlo,X
        CLC
        ADC base
        STA $FB
        LDA ordhi,X
        ADC base+1
        STA $FC
        LDY cur,X
rd:     LDA ($FB),Y
        CMP #$FF
        BNE note
        LDA #0
        STA cur,X
        BEQ next
note:   STA add+1
        CLC
add:    ADC #0
        STA $C000,X
        INC cur,X
next:   DEX
        BPL vloop
        RTS
cur:    .byte 0,0,0
base:   .byte lo(pats),hi(pats)
ordlo:  .byte 0,4,10
ordhi:  .byte 0,0,0
pats:   .byte 1,2,3,$FF
        .byte 4,5,6,7,8,$FF
        .byte 9,$FF
end:
"""


VOICE_POINTER = """
entry:  LDA #$C0
        STA $FC
        LDX #$02
voice:  LDA regs,X
        STA $FB
        LDA #$08
        LDY #$00
        STA ($FB),Y
        INY
        STA ($FB),Y
        DEX
        BPL voice
        JSR next
        JSR next
        RTS
next:   LDX row
        INC row
        LDA rows,X
        STA $FB
        LDA #hi(data)
        STA $FC
        LDY #$00
        LDA ($FB),Y
        STA $C010
        RTS
row:    .byte 0
regs:   .byte 0,7,14
rows:   .byte lo(data),lo(data+1),lo(data+2),lo(data+3)
data:   .byte 1,2,3,4
end:
"""


CARRIED = """
entry:  LDY #$01
        LDX #$04
loop:   TYA
        ASL A
        TAY
        STY $C000
        STY $C001
        DEX
        BNE loop
        RTS
end:
"""


OVERWRITTEN = """
entry:  LDY cell
        STA cell
        BEQ out
        STA $C000
out:    RTS
cell:   .byte 0
end:
"""


FOLDED_HEAD = (
    """
entry:  AND #$03
        STA n
        LDX #0
top:
"""
    + "".join(f"""
c{k}:     LDA f{k}
        BEQ c{k + 1}
        DEC f{k}
        TXA
        CLC
        ADC d{k}
        TAX
        STX $C000
        JMP out
""" for k in range(3))
    + """
c3:     LDA n
        BEQ out
        DEC n
        LDA #2
        STA f0
        STA f1
        STA f2
        JMP top
out:    RTS
n:      .byte 0
f0:     .byte 1
f1:     .byte 1
f2:     .byte 1
d0:     .byte 3
d1:     .byte 5
d2:     .byte 7
end:
"""
)


FOLDED_HEADS = (
    "entry:  AND #$03\n        STA n0\n        STA n1\n"
    + "".join(
        f"        LDX #0\ntop{p}:\n"
        + "".join(f"""
c{p}{k}:   LDA f{p}{k}
        BEQ {f"c{p}{k + 1}" if k + 1 < m else f"e{p}"}
        DEC f{p}{k}
        TXA
        {op}
        ADC d{p}{k}
        TAX
        STX $C00{p}
        JMP out{p}
""" for k in range(m))
        + f"e{p}:     LDA n{p}\n        BEQ out{p}\n        DEC n{p}\n        LDA #2\n"
        + "".join(f"        STA f{p}{k}\n" for k in range(m))
        + f"        JMP top{p}\nout{p}:\n"
        for p, (m, op) in enumerate(((4, "CLC"), (3, "SEC")))
    )
    + "        RTS\nn0:     .byte 0\nn1:     .byte 0\n"
    + "".join(
        f"f{p}{k}:    .byte 1\nd{p}{k}:    .byte {2 * k + 3}\n"
        for p, m in enumerate((4, 3))
        for k in range(m)
    )
    + "end:\n"
)


@pytest.mark.parametrize("name", sorted(OPS) + sorted(UNARY))
def test_op_semantics(prefix, tmp_path, name):
    """Every P-Code op through MLIR and C99, on edge values, against its meaning."""
    if name in OPS:
        sizes, out, meaning = OPS[name]
        fn = op_function(name.removesuffix("16"), sizes, out)
    else:
        size, out, extra, unary = UNARY[name]
        sizes, fn = (size, 1), op_function(name, (size,), out, extra)

        def meaning(a, _b, _s):
            return unary(a)

    p = cgen.Program(
        [fn],
        [(0x1000, "entry")],
        bytes(0x10000),
        set(),
        [W.IO],
        loaded=(0x10, 0x22),
        live=((0x10, 0x10 + sizes[0]), (0x14, 0x14 + sizes[1]), (0x20, 0x20 + out)),
    )
    c, h, info = cgen.render(p, header="t.h", prefix=prefix)
    lib = compiled(tmp_path, c, h)
    cells = {}
    for var, (org, end) in info["memory"].items():
        n = end - org + 1
        arr = (ctypes.c_uint8 * n).in_dll(lib, var)
        cells.update({org + i: (arr, i) for i in range(n)})
    for a in VALUES[sizes[0]]:
        for b in VALUES[sizes[1]] if name in OPS else [0]:
            for at, v, s in ((0x10, a, sizes[0]), (0x14, b, sizes[1])):
                for i, byte in enumerate(v.to_bytes(s, "little")):
                    if at + i in cells:
                        arr, j = cells[at + i]
                        arr[j] = byte
            lib.call(ctypes.cast(lib.entry, ctypes.c_void_p), 0)
            got = sum(cells[0x20 + i][0][cells[0x20 + i][1]] << 8 * i for i in range(out))
            assert got == meaning(a, b, sizes[0]) & (1 << 8 * out) - 1, (name, a, b)


def test_jump_facts_keep_computed_transfers_only():
    img, labels = W.assemble(W.JUMPTAB)
    pc = labels["entry"]
    facts = trace.collect(img, lambda s: [s.call(pc, a) for a in range(4)])
    kept = cgen.jump_facts(facts.to_dict(), bytes(img)).edges
    assert kept and all(img[src] in (0x60, 0x6C, 0x40) for src, _ in kept)
    assert len(kept) < len(facts.edges)


def test_parse_rejects_unknown_syntax():
    with pytest.raises(ValueError, match="custom op 'this' is unknown"):
        mlir.parse('"builtin.module"() ({\n  this is not mlir\n}) : () -> ()\n')


def test_program_lifted_from_init_state_matches_the_reference():
    """The entry lifted from the state init leaves, every byte it stored a variable (``free``),
    makes the reference's accesses and leaves its memory (but the dead stack below SP)."""
    img, labels, loaded = assemble(INITREL)
    state = provenance.run(img, labels["init"], [3], [W.IO])
    mem = bytearray(state.states[0].tobytes())
    prog = wholeprog.lift(
        mem, [labels["play"]], [W.IO], entry_sp=0xFD, loaded=loaded, free=state.values()
    )
    ref = bytearray(mem)
    for a in range(8):
        reg = harness.entry_regs(a)
        got = prog.call(mem, 0, a=a, reg=reg, log=True)["log"]
        want = wholeprog.reference_call(
            ref, labels["play"], a=a, reg=reg, volatile=[W.IO], log=True, clocked=False
        )
        assert got == want["log"]
        assert mem[0x200:] == ref[0x200:] and mem[:0x100] == ref[:0x100]


@pytest.mark.parametrize("sensitive", [(0xC005, 0xC000), tuple(range(0xC000, 0xC100))])
def test_sensitive_reads_are_kept(prefix, tmp_path, sensitive):
    img, labels, loaded = assemble(SENS)
    calls = entry_calls([0x15, 0x02, 0x20, 0x15])
    plain, _, _ = translate(prefix, img, labels, loaded)
    c, h, _ = translate(prefix, img, labels, loaded, sensitive=sensitive)
    assert plain.count("io_read") < c.count("io_read")
    play(tmp_path, c, h, img, labels, calls, sensitive)


@pytest.mark.parametrize("mode", [*MODES, "zpx"])
def test_pointer_from_a_table_reads_past_its_data(prefix, tmp_path, mode):
    """A read whose bases (a pointer table's words, through a zero-page pair with ``Y``, a pair
    read ``(zp,X)``, or self-modified operand cells) lie in the program replays every pattern;
    without the last pattern's terminator the cursor runs off the program and reads the
    memory there."""
    calls = [("init", 0)] + [("play", 0)] * 40
    for i, p2 in enumerate(("6, 7, 8, 9, 0", "6, 7, 8, 9")):
        img, labels, loaded = assemble(machine_src(mode, p2=p2))
        img[labels["end"] : labels["end"] + 0x400] = b"\x05" * 0x400
        c, h, _ = translate(prefix, img, labels, loaded, **WITH_INIT)
        play(tmp_path / str(i), c, h, img, labels, calls)


@pytest.mark.parametrize("mode", list(MODES))
def test_pointer_words_outside_the_program(prefix, tmp_path, mode):
    """A pointer table's word naming bytes outside the program (RAM it never loaded) reads
    the memory there."""
    src = machine_src(mode, lo2="$00", hi2="$40")
    check(prefix, tmp_path, src, [("init", 0)] + [("play", 0)] * 20, **WITH_INIT)


def test_unresolved_jump_traps(prefix, tmp_path):
    edit = ("entry:  AND #$03", "entry:  LDX tlo\n        STX tlo\n        AND #$03")
    img, labels, loaded = assemble(LOHI.replace(*edit))
    c, h, info = translate(prefix, img, labels, loaded)
    k = next(k for k, key in info["traps"].items() if key[0] == "ind")
    assert k in info["trap_info"]
    with pytest.raises(AssertionError, match="trap"):
        play(tmp_path, c, h, img, labels, [("entry", 1)])
    facts = trace.collect(img, lambda s: [s.call(labels["entry"], a) for a in range(4)])
    c, h, info = translate(prefix, img, labels, loaded, facts=facts)
    assert info["facts_edges"]
    (tmp_path / "facts").mkdir()
    play(tmp_path / "facts", c, h, img, labels, entry_calls(range(4), 2))


@pytest.mark.parametrize(
    "src,calls",
    [
        pytest.param(W.RECURSE + "end:\n", entry_calls(range(2), 8), id="W.RECURSE"),
        pytest.param(ADD16, entry_calls(range(0, 16, 3), 40), id="ADD16"),
        pytest.param(ANYPTR, entry_calls([32, 192, 0, 32]), id="ANYPTR"),
        pytest.param(BORROW, entry_calls(range(4), 3), id="BORROW"),
        pytest.param(BOUND, entry_calls([5, 0, 7, 1, 6, 2, 4, 3], 2), id="BOUND"),
        pytest.param(BRCALC, entry_calls(range(4), 2), id="BRCALC"),
        pytest.param(BRK2, entry_calls([0, 128, 129, 130, 131]), id="BRK2"),
        pytest.param(BRKVEC, entry_calls([0, 128, 129, 130, 131]), id="BRKVEC"),
        pytest.param(BRTAB, entry_calls([0, 1, 2, 3, 1]), id="BRTAB"),
        pytest.param(CALL_KEEPS, entry_calls(range(0, 256, 3)), id="CALL_KEEPS"),
        pytest.param(CARRIED, entry_calls([0]), id="CARRIED"),
        pytest.param(CASES, entry_calls(range(4), 2), id="CASES"),
        pytest.param(CHAIN, entry_calls([0, 1, 2, 3, 5, 9, 129]), id="CHAIN"),
        pytest.param(CHAIN_TAIL, entry_calls([0, 2, 0, 1, 0, 2, 0, 5, 9, 1, 0]), id="CHAIN_TAIL"),
        pytest.param(CLEAR, entry_calls([0, 0, 1, 0, 2, 0, 1, 0]), id="CLEAR"),
        pytest.param(CMDFX, entry_calls(range(4), 2), id="CMDFX"),
        pytest.param(CMP3, entry_calls([0, 15, 16, 128]), id="CMP3"),
        pytest.param(CONSTS, entry_calls(range(4), 4), id="CONSTS"),
        pytest.param(DATAPTR, entry_calls([0, 1, 2, 1, 0]), id="DATAPTR"),
        pytest.param(DATAWALK, entry_calls(range(4), 3), id="DATAWALK"),
        pytest.param(EFFECT, entry_calls(range(4), 3), id="EFFECT"),
        pytest.param(EXITS, entry_calls(range(4), 2), id="EXITS"),
        pytest.param(FARCOPY, entry_calls(range(4)), id="FARCOPY"),
        pytest.param(FIELDS, entry_calls(range(2), 4), id="FIELDS"),
        pytest.param(FLAG_ADC, entry_calls(range(4)), id="FLAG_ADC"),
        pytest.param(FLAG_ASL, entry_calls([0, 127, 128, 195, 255]), id="FLAG_ASL"),
        pytest.param(FLAG_CMP, entry_calls(range(4)), id="FLAG_CMP"),
        pytest.param(FLAG_LEFT, entry_calls(range(16)), id="FLAG_LEFT"),
        pytest.param(FLIP, entry_calls([2, 1, 2, 0, 2, 3, 1, 2]), id="FLIP"),
        pytest.param(FOLDED_HEAD, entry_calls(range(4), 2), id="FOLDED_HEAD"),
        pytest.param(FOLDED_HEADS, entry_calls(range(4), 2), id="FOLDED_HEADS"),
        pytest.param(FXSHARE, entry_calls(range(4), 2), id="FXSHARE"),
        pytest.param(GUARD, entry_calls(range(4)), id="GUARD"),
        pytest.param(ILLEGAL, entry_calls(range(0, 256, 7), 8), id="ILLEGAL"),
        pytest.param(INLINE, entry_calls(range(3)), id="INLINE"),
        pytest.param(IRRED, entry_calls(range(4), 2), id="IRRED"),
        pytest.param(KEEPS, entry_calls(range(4), 3), id="KEEPS"),
        pytest.param(LOHI, entry_calls(range(4)), id="LOHI"),
        pytest.param(LOHIFALL, entry_calls(range(4), 2), id="LOHIFALL"),
        pytest.param(NESTED_LATCH, entry_calls(range(2), 4), id="NESTED_LATCH"),
        pytest.param(NOTES, entry_calls([0] * 12), id="NOTES"),
        pytest.param(OOB, entry_calls([0], 64), id="OOB"),
        pytest.param(OPJMP, entry_calls([0, 1, 2, 3, 2, 0]), id="OPJMP"),
        pytest.param(OPSHARE, entry_calls([2, 5, 4, 1, 5, 0, 4, 5]), id="OPSHARE"),
        pytest.param(OVERWRITTEN, entry_calls([0, 3, 0, 5, 7]), id="OVERWRITTEN"),
        pytest.param(PAGE0, entry_calls([0, 1, 0, 1], 2), id="PAGE0"),
        pytest.param(PATCHED, entry_calls(range(4), 2), id="PATCHED"),
        pytest.param(PSTORE, entry_calls([0, 1, 2, 3, 1], 2), id="PSTORE"),
        pytest.param(PTRS, entry_calls([0, 1]), id="PTRS"),
        pytest.param(PTRS_WRITTEN, entry_calls([0, 1, 1, 0]), id="PTRS_WRITTEN"),
        pytest.param(PUSHIF, entry_calls([3, 255, 255, 2, 255, 0]), id="PUSHIF"),
        pytest.param(RECURSIVE, entry_calls(range(8)), id="RECURSIVE"),
        pytest.param(REGS, entry_calls([0, 1, 2, 3]), id="REGS"),
        pytest.param(RELOCATOR, entry_calls([0, 1, 1, 0, 1]), id="RELOCATOR"),
        pytest.param(RERUN, entry_calls(range(8)), id="RERUN"),
        pytest.param(SHARED, entry_calls(range(4), 2), id="SHARED"),
        pytest.param(SHORT, entry_calls(range(4), 3), id="SHORT"),
        pytest.param(SMCOP, entry_calls([0, 1, 1, 0, 1], 4), id="SMCOP"),
        pytest.param(STACKOP, entry_calls([0, 1, 2]), id="STACKOP"),
        pytest.param(STATUS_DECIMAL, entry_calls(range(0, 256, 3)), id="STATUS_DECIMAL"),
        pytest.param(
            STATUS_FROM_BYTE,
            entry_calls([a for a in range(0, 256, 3) if not a & 8]),
            id="STATUS_FROM_BYTE",
        ),
        pytest.param(STATUS_READ, entry_calls(range(0, 256, 5)), id="STATUS_READ"),
        pytest.param(STEP, entry_calls([0], 4), id="STEP"),
        pytest.param(STRADDLE, entry_calls([0, 1, 1, 0, 1, 0]), id="STRADDLE"),
        pytest.param(STRIDED, entry_calls([0], 6), id="STRIDED"),
        pytest.param(STRIDED_ALIASED, entry_calls(range(16), 3), id="STRIDED_ALIASED"),
        pytest.param(STRIDED_CALLED, entry_calls([0], 6), id="STRIDED_CALLED"),
        pytest.param(SUBS, entry_calls(range(8), 8), id="SUBS"),
        pytest.param(SWAPLOOP, entry_calls(range(4), 2), id="SWAPLOOP"),
        pytest.param(SWEEP, entry_calls([0, 1, 1, 0, 1], 2), id="SWEEP"),
        pytest.param(TABLES, entry_calls(range(4), 8), id="TABLES"),
        pytest.param(TAIL2, entry_calls(range(4), 2), id="TAIL2"),
        pytest.param(TAIL3, entry_calls(range(4), 2), id="TAIL3"),
        pytest.param(TRIPLED, entry_calls(range(256)), id="TRIPLED"),
        pytest.param(TWIN, entry_calls([0, 1, 1, 0]), id="TWIN"),
        pytest.param(TWOEXITS, entry_calls([0, 2, 4, 1]), id="TWOEXITS"),
        pytest.param(UNWIND, entry_calls(range(4), 2), id="UNWIND"),
        pytest.param(VOICES, entry_calls(range(4), 6), id="VOICES"),
        pytest.param(VOICE_POINTER, entry_calls([0]), id="VOICE_POINTER"),
        pytest.param(W.ARG_WRITTEN, entry_calls(range(3), 2), id="W.ARG_WRITTEN"),
        pytest.param(W.BRK_IMAGE, entry_calls(range(2)), id="W.BRK_IMAGE"),
        pytest.param(W.INLINE_ARGS, entry_calls(range(3), 2), id="W.INLINE_ARGS"),
        pytest.param(W.PUSH_RET, entry_calls(range(2)), id="W.PUSH_RET"),
        pytest.param(W.RTI_TABLE, entry_calls(range(4)), id="W.RTI_TABLE"),
        pytest.param(WRAP, entry_calls(range(0, 256, 15)), id="WRAP"),
        pytest.param(ZPCLEAR, entry_calls([0, 0]), id="ZPCLEAR"),
    ],
)
def test_entry_replay(prefix, tmp_path, src, calls):
    check(prefix, tmp_path, src, calls)


@pytest.mark.parametrize(
    "src",
    [
        pytest.param(STEP_CURSOR, id="STEP_CURSOR"),
        pytest.param(CELLS, id="CELLS"),
        pytest.param(STEPBACK, id="STEPBACK"),
        pytest.param(UNSET, id="UNSET"),
        pytest.param(ORDER, id="ORDER"),
        pytest.param(ORDERBAD, id="ORDERBAD"),
        pytest.param(CURSOR, id="CURSOR"),
        pytest.param(COUNTWRAP, id="COUNTWRAP"),
        pytest.param(COUNTPAST, id="COUNTPAST"),
        pytest.param(COUNTDOWN, id="COUNTDOWN"),
        pytest.param(OPFLAGS, id="OPFLAGS"),
        pytest.param(TOGGLED, id="TOGGLED"),
        pytest.param(INITA, id="INITA"),
        pytest.param(INITREL, id="INITREL"),
        pytest.param(SHAREDOUT, id="SHAREDOUT"),
        pytest.param(UNPACK, id="UNPACK"),
        pytest.param(ORIGIN, id="ORIGIN"),
        pytest.param(STOPPER, id="STOPPER"),
        pytest.param(CELLSUM, id="CELLSUM"),
        pytest.param(INDXREC, id="INDXREC"),
        pytest.param(INDXREC_SITES, id="INDXREC_SITES"),
    ],
)
def test_init_replay(prefix, tmp_path, src):
    img, labels, loaded = assemble(src)
    accs = (0, 1)
    c, _, info = translate(prefix, img, labels, loaded, accs=accs, **WITH_INIT)
    for a in accs:
        calls = [("init", a)] + [("play", 0)] * 120
        play(tmp_path / str(a), c, info["headers"], img, labels, calls)


@pytest.mark.parametrize("reads", [False, True])
def test_interrupt_frame_status(prefix, tmp_path, reads):
    """A ``BRK`` handler's ``RTI`` restores the flags the frame saved; the status byte is
    packed only for a handler reading the frame as data (``TSX; LDA $0101,X``)."""
    src = BRKFLAGS.replace(
        "FRAME", "TSX\n        LDA $0101,X\n        STA $C004" if reads else "NOP"
    )
    calls = [("entry", 0)] + entry_calls([0x80, 0x81, 0x82, 0x83], 2)
    check(prefix, tmp_path, src, calls)


def test_data_driven_opcode_change(prefix, tmp_path):
    img, labels, loaded = assemble(DATAOP)
    c, _, info = translate(prefix, img, labels, loaded, accs=[0, 1], **WITH_INIT)
    [trap] = [k for k, key in info["traps"].items() if key == ("deopt", labels["dir"])]
    for acc in (0, 1):
        calls = [("init", acc)] + [("play", 0)] * 4
        play(
            tmp_path / str(acc),
            c,
            info["headers"],
            img,
            labels,
            calls,
            trap=(1, trap) if acc else None,
        )


def carried_copies(n):
    """``n`` copies of ``LDA $1k; AND #3; TAX; LDA lo,X; STA op+1; LDA hi,X; STA op+2; LDX #0;
    op: JMP`` to four arms storing a constant and going on to the next copy, copy ``k``'s
    bytes at a stride, its tables its own."""
    out = ["entry:  " + "\n        ".join(f"STA $1{k}" for k in range(n))]
    for k in range(n):
        out += [f"v{k}:     LDA $1{k}\n        AND #$03\n        TAX\n        LDA tl{k},X"]
        out += [f"        STA j{k}+1\n        LDA th{k},X\n        STA j{k}+2\n        LDX #$00"]
        out.append(f"j{k}:     JMP a{k}0")
        for j in range(4):
            out += [f"a{k}{j}:    LDA #${j + 1:02X}\n        STA $C0{8 * k + j:02X}"]
            out.append(f"        JMP v{k + 1}")
        for half in ("lo", "hi"):
            out.append(f"t{half[0]}{k}:    .byte " + ",".join(f"{half}(a{k}{j})" for j in range(4)))
    return "\n".join(out + [f"v{n}:     RTS", "end:"]) + "\n"


UNTAKEN = """
entry:  LDX #$00
loop:   LDA tab,X
        BMI neg
        STA $C040
        INX
        CPX #$04
        BNE loop
        RTS
neg:    EOR #$FF
        STA $C041
        INX
        CPX #$04
        BNE loop
        RTS
tab:    .byte 1,2,3,4
end:
"""
IOCLEAR = """
init:   LDA #$00
        LDY #$03
clr:    STA $C010,Y
        DEY
        BPL clr
        LDA #$11
        STA cell
        STA $C020
put:    LDA #$22
        STA cell+1
done:   RTS
play:   LDA cell
        STA $C000
        LDA cell+1
        STA $C001
        RTS
cell:   .byte 0, 0
end:
"""
DATAIO = """
init:   LDY #$00
        LDA #$0F
        STA $C018
        JSR seq
        BPL done
        STA $C010
done:   RTS
play:   AND #$07
        TAY
        JSR seq
        STA $C000
        RTS
seq:    LDA order,Y
        RTS
order:  .byte 1,2,3,4,5,6,7,8
end:
"""


def probed(src):
    """``src`` with init first storing a volatile byte it reads: its run depends on the
    device, so it is replayed, not translated."""
    head = "init:   PHA\n        LDA $C030\n        STA probe\n        PLA\n       "
    return src.replace("init:", head, 1).replace("end:", "probe:  .byte 0\nend:")


def test_untaken_path_and_data_invariance(prefix, tmp_path):
    img_a, labels, loaded = assemble(UNTAKEN)
    img_b, _, _ = assemble(UNTAKEN, patch={"tab": [1, 0x80, 3, 0xFF]})
    c_a, h_a, _ = translate(prefix, img_a, labels, loaded)
    c_b, h_b, _ = translate(prefix, img_b, labels, loaded)
    assert c_a == c_b and h_a != h_b
    play(tmp_path, c_a, h_b, img_b, labels, entry_calls([0], 3))


def test_relocation_invariance(prefix, tmp_path):
    """The ``.c`` is the same at either origin, the ``.h`` not; an odd ``A`` makes a pointer of
    two words' halves, whose read replays too."""
    outs = []
    for org in (0x1000, 0x2345):
        img, labels, loaded = assemble(RELOC, org)
        c, h, _ = translate(prefix, img, labels, loaded)
        for calls in (entry_calls([0, 2, 2, 0], 2), entry_calls([0, 2, 1, 3])):
            play(tmp_path, c, h, img, labels, calls)
        outs.append((c, h))
    assert outs[0][0] == outs[1][0] and outs[0][1] != outs[1][1]
    numbers = {int(w.rstrip("u"), 16) for w in words(outs[0][0]) if w.startswith("0x")}
    assert not numbers.intersection([*range(0x1000, 0x2000), *range(0x2300, 0x2400)])


def test_split_units_replay_each_state(prefix, tmp_path):
    """Split into units, a replayed init's ``.c`` is its entries' units, the shared routine's
    and the state's, each defined once; the units built together replay each state from its
    own ``.h`` as the one ``.c`` does."""
    img, labels, loaded = assemble(SHAREDOUT)
    ents, states, name = starts(img, labels, ("init", "play", "poke"), 0, range(2))
    inputs = cgen.Translation(loaded=loaded, states=states, prologue=name, iterator=True)
    files, _, info = cgen.translate(
        img,
        ents,
        [W.IO],
        translation=inputs,
        output=cgen.Output(header="t.h", prefix=prefix, split=True),
    )
    assert {"t_play.c", "t_poke.c", "t_state.c"} <= files.keys()
    calls = [("play", 0), ("poke", 0)] * 3
    for acc, h in info["headers"].items():
        d = tmp_path / str(acc)
        d.mkdir()
        (d / "t.h").write_text(h)
        for name, text in files.items():
            (d / name).write_text(text)
        lib = harness.build(sorted(d.glob("t_*.c")), d / "t.so")
        pcs = {n: labels[n] for n in ("init", "play", "poke")}
        got = harness.replay(lib, img, pcs, [("init", acc)] + calls, [W.IO], noarg={"init"})
        assert got == 1 + len(calls)


def test_init_io_writes_data_decides_are_replayed(prefix, tmp_path):
    """An I/O write the data makes conditional is one of the writes the header replays in
    order of an init that is replayed: the same ``.c`` for either data."""
    texts = set()
    for first in (1, 0x81):
        img, labels, loaded = assemble(probed(DATAIO), patch={"order": [first]})
        c, h, _ = translate(prefix, img, labels, loaded, ("init", "play"), init=0, accs=[0])
        (tmp_path / str(first)).mkdir()
        calls = [("init", 0)] + [("play", k) for k in range(4)]
        play(tmp_path / str(first), c, h, img, labels, calls)
        texts.add(c)
    assert len(texts) == 1


def test_cursor_stepped_by_a_modelled_read_replays(prefix, tmp_path):
    """A cursor stepped by an I/O read replays, whether the model answers the read with 0 or 1
    or it may answer any byte."""
    img, labels, loaded = assemble(TO.POLLED)
    img[0xC003] = 1
    ents, states, name = starts(img, labels, ("init", "play"), 0, range(4))

    for i, model in enumerate((TO.STEP, None)):
        c, _, info = cgen.translate(
            img,
            ents,
            [W.IO],
            translation=cgen.Translation(
                loaded=loaded,
                states=states,
                prologue=name,
                iterator=True,
                devices=model,
            ),
            output=cgen.Output(prefix=prefix, header="t.h"),
        )
        for acc in range(4):
            calls = [("init", acc)] + [("play", 0)] * 150
            play(tmp_path / str(i), c, info["headers"], img, labels, calls)


@pytest.mark.parametrize("name", ["JUMPTAB", "JMPIND", "PUSHRTS"])
@pytest.mark.parametrize("traced", [True, False])
def test_computed_transfers(prefix, tmp_path, name, traced):
    img, labels = W.assemble(getattr(W, name))
    pc = labels["entry"]
    facts = trace.collect(img, lambda s: [s.call(pc, a) for a in range(4)]) if traced else None
    c, h, info = translate(prefix, img, labels, (0x1000, 0x1900), facts=facts)
    if traced:
        assert info["facts_edges"]
    else:
        assert all(key[0] != "ind" for key in info["traps"].values())
    play(tmp_path, c, h, img, labels, entry_calls(range(4), 3))


@pytest.mark.parametrize("clear", [True, False])
def test_status_parameter(prefix, tmp_path, clear):
    start = "CLC\n        " if clear else ""
    src = f"entry:  {start}ADC #$01\n        STA $C000\n        RTS\nend:\n"
    _, _, info = check(prefix, tmp_path, src, entry_calls([0, 5, 0xFF]))
    assert info["status"] == ([] if clear else ["entry"])


@pytest.mark.parametrize(
    "src",
    [
        pytest.param(TO.STREAM, id="TO.STREAM"),
        pytest.param(TO.FAR, id="TO.FAR"),
        pytest.param(TO.SIGN, id="TO.SIGN"),
        pytest.param(TO.WRITTEN, id="TO.WRITTEN"),
        pytest.param(TO.UNTESTED, id="TO.UNTESTED"),
        pytest.param(TO.SET, id="TO.SET"),
        pytest.param(TO.CURSOR, id="TO.CURSOR"),
        pytest.param(TO.COUNTED, id="TO.COUNTED"),
    ],
)
def test_record_walks(prefix, tmp_path, src):
    img, labels, loaded = assemble(src)
    c, _, info = translate(prefix, img, labels, loaded, accs=range(4), **WITH_INIT)
    for acc in range(4):
        play(
            tmp_path / str(acc),
            c,
            info["headers"],
            img,
            labels,
            [("init", acc)] + [("play", acc)] * 150,
        )


@pytest.mark.parametrize("src", [IOCLEAR, probed(IOCLEAR)], ids=["direct", "probe"])
def test_init_io_write_order(prefix, tmp_path, src):
    img, labels, loaded = assemble(src)
    c, h, info = translate(prefix, img, labels, loaded, accs=(0,), **WITH_INIT)
    assert info["prologue"] == "replayed"
    play(tmp_path, c, h, img, labels, [("init", 0)] + [("play", 0)] * 8)

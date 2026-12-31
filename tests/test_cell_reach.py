"""Check the storage and device accesses of certified programs."""

import ctypes

import pytest

import test_certified as C
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen
from deity_informant.cgen import harness

pytestmark = T.pytestmark


def lifted(prefix, src, sensitive=()):
    """``(labels, img, c, info)`` of ``src`` lifted from both start states with its run facts."""
    img, labels, loaded = T.assemble(src)
    entries, states, name = C.started(img, labels, ("init", "play"), [0, 1])
    c, _, info = cgen.translate(
        img,
        entries,
        [T.W.IO],
        sensitive,
        translation=cgen.Translation(
            loaded=loaded,
            states=states,
            prologue=name,
            iterator=True,
            proof=C.proof(img, labels, ("init", "play"), accs=[0, 1]),
        ),
        output=cgen.Output(header="t.h", prefix=prefix),
    )
    return labels, img, c, info


#: Play steps a counter over three into an immediate operand (``arg``) and increments the
#: byte an instruction's own operand names: its address comes from a table by a selector.
def patched_operand(cells):
    """The program whose selector picks among ``cells``, a device register after them."""
    at = (*cells, "$C020")
    pick = ",".join(str(k % len(cells)) for k in range(3))
    return f"""
init:   RTS
play:   LDX cur
        INX
        CPX #$03
        BNE keep
        LDX #$00
keep:   STX cur
        LDY pick,X
        LDA lows,Y
        STA put+1
        LDA highs,Y
        STA put+2
put:    INC $1234
arg:    LDA #$05
        STA $C010
two:    LDA #$07
        STA $C011
        RTS
cur:    .byte 0
pick:   .byte {pick}
lows:   .byte {",".join(f"lo({a})" for a in at)}
highs:  .byte {",".join(f"hi({a})" for a in at)}
end:
"""


#: Play patches an immediate operand (``arg``), then writes and reads a buffer through a
#: zero-page pointer summed from state, which later in the call holds a device's address: the
#: lift cannot tell its accesses from the device's.
def device_pointer(before, after):
    """The program with its buffer among code: ``before`` and ``after`` place ``arg``."""
    return f"""
init:   LDA #lo(buf)
        STA base
        LDA #hi(buf)
        STA base+1
        RTS
play:   LDX cur
        INX
        CPX #$03
        BNE keep
        LDX #$00
keep:   STX cur
        LDA #$55
        STA arg+1
        LDA cur
        ASL A
        PHP
        CLC
        ADC base
        STA $FB
        LDA #$00
        ROL A
        PLP
        ADC base+1
        STA $FC
        LDY #$01
        TXA
        STA ($FB),Y
        CLC
        ADC ($FB),Y
        STA $C011
        LDA #$20
        STA $FB
        LDA #$C0
        STA $FC
        TXA
        STA ($FB),Y
        INC base
        DEC base
        INC base+1
        DEC base+1
        JMP arg
{before}
arg:    LDA #$05
        STA $C010
        RTS
{after}
cur:    .byte 0
base:   .byte 0,0
end:
"""


#: Play patches an immediate operand (``arg``) and leaves through an address it pushes from a
#: table: ``RTS`` makes a throw-away read at it.
PUSHED = """
init:   RTS
play:   LDX cur
        INX
        CPX #$03
        BNE keep
        LDX #$00
keep:   STX cur
        STX arg+1
        LDA sel,X
        ASL A
        TAY
        LDA vecs+1,Y
        PHA
        LDA vecs,Y
        PHA
        RTS
one:    LDA #$01
        STA $C011
arg:    LDA #$05
        STA $C010
two:    RTS
cur:    .byte 0
sel:    .byte 0,1,2
vecs:   .byte lo(one-1),hi(one-1),lo(arg-1),hi(arg-1),lo(two-1),hi(two-1)
end:
"""


@pytest.mark.parametrize("operands", [("arg",), ("arg", "two")])
def test_patched_increment_reaches_its_operands(prefix, tmp_path, operands):
    labels, img, c, info = lifted(prefix, patched_operand([f"{name}+1" for name in operands]))
    spans = info["memory"].values()
    for name in operands:
        assert any(lo <= labels[name] + 1 <= hi for lo, hi in spans)
    assert not any(lo <= 0xC020 <= hi for lo, hi in spans)
    C.plays(tmp_path, img, labels, c, info, 9)


@pytest.mark.parametrize("alias", [False, True])
def test_pointer_stores_and_patched_immediate(prefix, tmp_path, alias):
    """The last buffer byte can alias the patched immediate."""
    src = (
        device_pointer("buf:    .byte 0,0,0,0", "")
        if alias
        else device_pointer("", "buf:    .byte 0,0,0,0,0,0")
    )
    labels, img, c, info = lifted(prefix, src)
    assert (labels["buf"] + 5 == labels["arg"] + 1) == alias
    assert not any(lo <= 0xC021 <= hi for lo, hi in info["memory"].values())
    C.plays(tmp_path, img, labels, c, info, 9)


def test_bounded_return_read_misses_the_device(prefix, tmp_path):
    sensitive = (0xC0FF,)
    labels, img, c, info = lifted(prefix, PUSHED, sensitive)
    for acc, h in info["headers"].items():
        T.play(
            tmp_path / str(acc), c, h, img, labels, [("init", acc)] + [("play", 0)] * 9, sensitive
        )


INPUT_RETURN = """
entry:  LDA $C012
        PHA
        LDA $C011
        PHA
        RTS
one:    LDA #$01
        STA $C010
        RTS
end:
"""


@pytest.mark.parametrize("device", [False, True])
def test_return_reads_device_before_indirect_exit(prefix, tmp_path, device):
    """An input selects a dummy RTS read of code or a sensitive register."""
    img, labels, loaded = T.assemble(INPUT_RETURN)
    address = 0xC0FF if device else labels["one"]
    img[0xC011:0xC013] = address.to_bytes(2, "little")
    sensitive = (0xC0FF,)
    c, h, info = T.translate(prefix, img, labels, loaded, sensitive=sensitive)
    [trap] = [k for k, t in info["trap_info"].items() if t["kind"] == "ind"]
    lib = T.compiled(tmp_path, c, h)
    harness.replay(
        lib, img, {"entry": labels["entry"]}, [("entry", 0)], [T.W.IO], sensitive, trap=(0, trap)
    )
    assert ctypes.c_uint32.in_dll(lib, "logn").value == int(device)
    if device:
        assert ctypes.c_uint16.in_dll(lib, "loga").value == address

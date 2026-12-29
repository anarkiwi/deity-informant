"""The bytes an access touches when the C generator decides cells (``docs/cgen.md``, *State*):
an I/O call's certified addresses, the one byte a patched operand names on every certified run,
and none of a throw-away read's."""

import re

import test_certified as C
import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen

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
        loaded=loaded,
        header="t.h",
        states=states,
        prologue=name,
        prefix=prefix,
        proof=C.proof(img, labels, ("init", "play"), accs=[0, 1]),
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


def test_an_access_the_runs_keep_at_one_cell_is_that_cell(prefix, tmp_path):
    """The increment's address is any word to the lift and one patched immediate on every
    certified run: it is that cell's variable. Both states replay."""
    labels, img, c, info = lifted(prefix, patched_operand(["arg+1"]))
    cell = "counter_state0"
    assert info["state"]["vars"][cell] == labels["arg"] + 1
    assert f"++{cell};" in T.body_of(c, "play")
    assert f"io_write(0xC010, {cell});" in T.body_of(c, "play")
    C.plays(tmp_path, img, labels, c, info, 9)


def test_bytes_an_access_reaches_together_stay_bytes(prefix, tmp_path):
    """The increment reaches two patched immediates over the runs: neither is a variable of
    its own, so both stay bytes of memory it indexes. Both states replay."""
    labels, img, c, info = lifted(prefix, patched_operand(["arg+1", "two+1"]))
    body = T.body_of(c, "play")
    assert not re.search(r"io_write\(0xC01[01], (?:S_|\w+_state)", body)
    C.plays(tmp_path, img, labels, c, info, 9)


def test_an_io_call_touches_its_certified_addresses(prefix, tmp_path):
    """The accesses through the pointer may reach a device to the lift and take the buffer
    alone on every certified run: it reads and writes the buffer directly, by no bounds
    search, and the patched immediate stays a variable. Both states replay."""
    src = device_pointer("", "buf:    .byte 0,0,0,0,0,0")
    labels, img, c, info = lifted(prefix, src)
    body = T.body_of(c, "play")
    assert not re.search(r"\b(rd|wr|io_read)\(", body)
    assert "io_write(0xC010, io_data_state0);" in body
    C.plays(tmp_path, img, labels, c, info, 9)


def test_a_pointer_store_updates_the_promoted_immediate(prefix, tmp_path):
    """The last buffer byte aliases the immediate. A pointer store replaces its fixed value
    on the calls reaching it, and both states replay."""
    src = device_pointer("buf:    .byte 0,0,0,0", "")
    labels, img, c, info = lifted(prefix, src)
    cell = "io_data_state0"
    assert info["state"]["vars"][cell] == labels["arg"] + 1
    body = T.body_of(c, "play")
    assert "wr(" in body
    assert f"io_write(0xC010, {cell});" in body
    C.plays(tmp_path, img, labels, c, info, 9)


def test_a_throw_away_read_the_code_bounds_is_none(prefix, tmp_path):
    """With a read-sensitive register the ``RTS``'s throw-away read at an address of a constant
    table lies in the code: it is no read and reaches no cell, so the patched immediate stays a
    variable. Both states replay."""
    labels, img, c, info = lifted(prefix, PUSHED, (0xC0FF,))
    body = T.body_of(c, "play")
    assert "io_touch(" not in body and "rd(" not in body
    assert "io_write(0xC010, io_data_state0);" in body
    C.plays(tmp_path, img, labels, c, info, 9)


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


def test_a_throw_away_read_reaches_io_alone(prefix):
    """One at an address an input decides reads the volatile ranges alone: its address among the
    constant code traps nothing."""
    img, labels, loaded = T.assemble(INPUT_RETURN)
    c, _, _ = T.translate(prefix, img, labels, loaded, sensitive=(0xC0FF,))
    assert "io_touch(" in c and "rd(" not in c

"""Device polling loops: entries' polls lifted as loops, and the inits a machine runs that poll."""

import pytest
from jennings.devices.mpu6502 import NativeMPU
from jennings.memory import NativeMemory

import synthdev as D
import wholeprog_progs as W
from deity_informant_evidence import provenance
from deity_informant import NATIVE, cgen

pytestmark = pytest.mark.skipif(not NATIVE, reason="needs the native extension")

#: The I/O ranges: the test device and the synthetic display, its line counter beamed by the
#: jennings core.
VOLATILE = (W.IO, (D.DISP, D.DISP + 0x100))
#: The I/O block the core maps for both.
IO_BLOCK = (0xC000, 0xD000)


def machine(count=3, flag=0xC1, addr=0xC00D, volatile=VOLATILE):
    """An :mod:`deity_informant_evidence.provenance` machine on the jennings core with the
    display's line
    counter, ``addr`` answering 0 to its first ``count`` reads, then ``flag``; ``volatile``
    accesses logged ``(addr, value, write)``."""

    def run(mem, pc, a):
        m = NativeMemory(bytes(mem))
        m.raster_model(D.LINE, D.CTRL, 7, D.CYCLES_PER_LINE, D.LINES)
        m.io = IO_BLOCK
        seen = [0]

        def status(_):
            seen[0] += 1
            return flag if seen[0] > count else 0

        m.subscribe_to_read([addr], status)
        io, stored = [], set()

        def vol(x):
            return any(lo <= x < hi for lo, hi in volatile)

        def wrote(x, v):
            stored.add(x)
            if vol(x):
                io.append((x, v, True))

        def read(x):
            if vol(x):
                io.append((x, flag if x == addr and seen[0] > count else m[x], False))

        m.observe_data_access(on_read=read, on_write=wrote, stack=True)
        NativeMPU(memory=m).run_to_rts(pc, a, 10_000_000)
        m.observe_data_access(None, None)
        mem[:] = bytes(m[0:0x10000])
        return io, stored

    return run


def lifted(src, **kw):
    """``(program, labels)`` of ``src``'s ``init`` and ``play`` lifted on :func:`machine`."""
    img, labels = W.assemble(src, 0x1000)
    states = provenance.starts(img, labels["init"], VOLATILE, range(2), machine(**kw))
    p, _ = cgen.lift(
        img,
        [(labels["play"], "play")],
        VOLATILE,
        loaded=(0x1000, labels["end"]),
        states=states,
        prologue="init",
        iterator=True,
    )
    return p, labels


PLAY = """
play:   LDA choice
        STA $C000
        RTS
choice: .byte 0
cnt:    .byte 0
end:
"""

RASTER = f"""
init:   LDX #$30
wait:   CPX ${D.LINE:04X}
        BNE wait
        STA choice
        LDA #$11
        STA $C020
        RTS
""" + PLAY

#: Waits on bit 7 of ``$C00D``; ``V`` differs between the bytes it leaves on, unread after.
TIMER = """
init:   STA choice
wait:   BIT $C00D
        BPL wait
        LDA #$11
        STA $C020
        RTS
""" + PLAY

#: The polled byte left in ``A`` and stored: the raster line it waits for.
KEPT = f"""
init:   STA choice
wait:   LDA ${D.LINE:04X}
        CMP #$30
        BNE wait
        STA cnt
        RTS
""" + PLAY

#: The polled byte left in ``A`` and stored: any with bit 7 set.
STATUS = """
init:   STA choice
wait:   LDA $C00D
        BPL wait
        STA cnt
        RTS
""" + PLAY

#: A loop that stores while it polls: no polling loop.
STORING = """
init:   STA choice
wait:   INC cnt
        LDA $C00D
        BPL wait
        RTS
""" + PLAY

#: A loop counting its passes in a register init stores after it.
COUNTING = """
init:   STA choice
        LDX #0
wait:   INX
        LDA $C00D
        BPL wait
        STX cnt
        RTS
""" + PLAY


#: The entry waiting on bit 7 of ``$C00D``.
PLAYWAIT = """
init:   STA choice
        RTS
play:   LDA choice
wait:   BIT $C00D
        BPL wait
        STA $C000
        RTS
choice: .byte 0
end:
"""


def test_play_polling_is_a_loop_reading_the_device():
    """A polling loop in an entry called any number of times is lifted as the loop it is,
    reading the device each pass; the init beside it is replayed and lifts no function."""
    p, labels = lifted(PLAYWAIT)
    fn = next(fn for fn in p.funcs if fn["pc"] == labels["play"])
    loads = [op[2][0] for b in fn["blocks"] for op in b["ops"] if op[0] == "LOAD"]
    assert any(vn[0] == "c" and vn[1] == 0xC00D for vn in loads)
    assert labels["init"] not in {f["pc"] for f in p.funcs}

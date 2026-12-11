"""A synthetic device model for the device and cgen tests, at no real machine's addresses.

A display block (latches, a line counter, a raster flag), a tone generator (three voices of
seven write-only registers and a derived output) and a timer (an acknowledged status register
with a fold), each mirrored, with register names.
"""

from deity_informant.devices import (
    ALL,
    Model,
    Named,
    counter,
    derived,
    latch,
    status,
    write_only,
)

DISP, TONE, TIMER = 0xC800, 0xC900, 0xCA00
#: Voice 3's control register and its bits.
CTRL3 = TONE + 0x12
TEST, PULSE = 0x08, 0x40
#: Lines of a frame: a compare line below it recurs.
LINES = 262
#: The display's line counter, the control register holding its bit 8 as bit 7, and the
#: cycles a line takes.
LINE, CTRL, CYCLES_PER_LINE = DISP + 0x12, DISP + 0x11, 65

_FLAGS = frozenset(f | b for f in range(32) for b in (0, 0x80))
_IRQ = frozenset(0x70 | f | b for f in range(16) for b in (0, 0x80))
_GROUPS = {"TONE_V_AD": (TONE + 5, 7, 3), "TONE_V_CTRL": (TONE + 4, 7, 3)}
_SINGLE = {TONE + 0x18: "TONE_MODE_VOL", TONE + 0x1B: "TONE_OSC3", TIMER + 0x0D: "TIMER_ICR"}


def osc3(state, _at):
    """Voice 3's output: a pulse 0 or $FF, 0 under the test bit, else any byte."""
    c = state.held(CTRL3)
    if c is None:
        return ALL
    if c & 0xF0 == PULSE:
        return {0, 0xFF}
    return {0} if c & TEST else ALL


def _flags_recur(state, addr):
    """The timer's flag while it runs continuously with its interrupt masked off."""
    base = addr & 0xFF00
    mask, c = state.held(base + 0x0D), state.held(base + 0x0E)
    if c is None or c & 0x29 != 1 or mask is None or mask & 1:
        return []
    return [frozenset(v for v in _FLAGS if v & 1)]


def _mask(prev, value):
    """The interrupt mask a write leaves: bit 7 sets the bits given, else clears them."""
    if value & 0x80:
        return None if prev is None else prev | value & 0x1F
    if value & 0x1F == 0x1F:
        return 0
    return None if prev is None else prev & ~value & 0x1F


def _irq_recur(state, _addr):
    """The raster flag, its compare line one every frame reaches and its interrupt off."""
    ctl, line, on = (state.held(DISP + r) for r in (0x11, 0x12, 0x1A))
    if None in (ctl, line, on) or on & 1 or (ctl & 0x80) << 1 | line >= LINES:
        return []
    return [frozenset(v for v in _IRQ if v & 1)]


def named(addr):
    """The register named at ``addr``, or None: unnamed, or a mirror."""
    if MODEL.canon(addr) != addr:
        return None
    if addr in _SINGLE:
        return Named(_SINGLE[addr], None, addr)
    for name, (base, stride, n) in _GROUPS.items():
        k, r = divmod(addr - base, stride)
        if r == 0 and 0 <= k < n:
            return Named(name, k, base, stride)
    return None


#: The synthetic machine's devices.
MODEL = Model(
    {
        **{DISP + r: latch() for r in range(0x11)},
        DISP + 0x11: counter(live=0x80, mask=0x7F),
        DISP + 0x12: counter(),
        DISP + 0x19: status(lambda s, t: _IRQ, _irq_recur),
        DISP + 0x1A: latch(0x0F, ones=0xF0),
        **{DISP + r: latch(0x0F, ones=0xF0) for r in range(0x20, 0x2F)},
        **{TONE + r: write_only() for r in range(0x20)},
        TONE + 0x1B: derived(osc3, CTRL3, 0xFE),
        **{TIMER + r: write_only() for r in range(0x10)},
        TIMER + 0x0D: status(lambda s, t: _FLAGS, _flags_recur, ack=True, fold=_mask),
        TIMER + 0x0E: latch(0xEF),
    },
    mirrors=((DISP, TONE, 0x40), (TONE, TIMER, 0x20), (TIMER, TIMER + 0x100, 0x10)),
    names=named,
)

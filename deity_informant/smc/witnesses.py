"""Banked-machine witness programs, labelled by the banked oracle (:mod:`.banked`).

Each gadget pages a ROM or the I/O window out, writes the RAM under it and fetches through
another configuration, or takes interrupts whose handlers patch code fetched later: the
banking and interrupt scenario families the flat CPU oracle cannot reach.
"""

from __future__ import annotations

from dataclasses import dataclass

from deity_informant_6502.call_layout import ENCODING, STACK

from .asm import assemble
from .banked import IDLE, BankedOracle
from .machines import IRQ_HOOK, NMI_HOOK, PORT_MASK

__all__ = ["MachineWitness", "witnesses", "base_image"]


def base_image():
    """RAM before a witness loads: zero, the port driving every bit with all paged in."""
    img = bytearray(0x10000)
    img[0], img[1], img[IDLE] = PORT_MASK, PORT_MASK, ENCODING["RTS", "impl"]
    return img


@dataclass
class MachineWitness:
    """A banked witness: its source, entry calls ``(a,)`` and the interrupts its run takes
    (``interrupts`` at instruction counts, ``frames`` IRQs a frame of cycles apart), with
    ``hooks`` ``(addr, label)`` placing a ``JMP label`` where a ROM vector points."""

    name: str
    source: str
    org: int = 0x1400
    calls: tuple = ((0,),)
    interrupts: tuple = ()
    frames: int = 0
    hooks: tuple = ()

    def image(self):
        img, labels = assemble(self.source, self.org)
        base = base_image()
        for addr in range(STACK.stop, len(base)):
            if img[addr]:
                base[addr] = img[addr]
        for hook, label in self.hooks:
            tgt = labels[label]
            base[hook : hook + 3] = bytes([ENCODING["JMP", "abs"], tgt & 0xFF, tgt >> 8])
        return base, labels

    def oracle_calls(self):
        """``(image, labels, calls)``: the image and the calls of its entry."""
        base, labels = self.image()
        entry = labels["entry"]
        return base, labels, [(entry, c[-1] if c else 0) for c in self.calls]

    def run(self):
        base, _, calls = self.oracle_calls()
        oracle = BankedOracle(base)
        return oracle.run(calls, interrupts=self.interrupts, frames=self.frames)


# Page the high ROM out, write the RAM under its RTS, page it back and call it.
_ROM_VS_RAM = """
entry:  LDA #$05
        STA $01
        LDA #$00
        STA $F000
        LDA #$07
        STA $01
        JSR $F000
        STA $C000
        RTS
"""

# Write code into the RAM under the high ROM (paged in), page the ROM out and run it.
_RAM_UNDER_ROM = """
entry:  LDA #$A9
        STA $F07E
        LDA #$42
        STA $F07F
        LDA #$60
        STA $F080
        LDA #$05
        STA $01
        JSR $F07E
        LDX #$07
        STX $01
        STA $C000
        RTS
"""

# Page the I/O window out, write code into the RAM under it and run it.
_RAM_UNDER_IO = """
entry:  LDA #$03
        STA $01
        LDA #$A9
        STA $C800
        LDA #$33
        STA $C801
        LDA #$60
        STA $C802
        JSR $C800
        LDX #$07
        STX $01
        STA $C000
        RTS
"""

# IRQ and NMI handlers patching an operand the interrupted loop fetches next.
_PATCH = """
entry:  LDX #$00
loop:   LDA #$11
        STA $C001
        INX
        CPX #$40
        BNE loop
        RTS
irq:    PHA
        LDA #$99
        STA loop+1
        PLA
        RTI
nmi:    PHA
        LDA #$77
        STA loop+1
        PLA
        RTI
"""

# A frame IRQ handler that increments its own next operand.
_FRAME = """
entry:  RTS
hdlr:   INC next+1
next:   LDA #$00
        STA $C002
        RTI
"""


def witnesses():
    """The banked witnesses to label with the banked oracle."""
    return [
        MachineWitness("rom_vs_ram", _ROM_VS_RAM, calls=((0,), (0,))),
        MachineWitness("ram_under_rom", _RAM_UNDER_ROM, calls=((0,), (0,))),
        MachineWitness("ram_under_io", _RAM_UNDER_IO, calls=((0,), (0,))),
        MachineWitness(
            "interrupt_patch",
            _PATCH,
            interrupts=((20, "irq"), (60, "nmi")),
            hooks=((IRQ_HOOK, "irq"), (NMI_HOOK, "nmi")),
        ),
        MachineWitness("frame_patch", _FRAME, frames=3, hooks=((IRQ_HOOK, "hdlr"),)),
    ]

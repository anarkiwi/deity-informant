"""Machine descriptions the SMC scenario space, feasibility and classifier are read against.

Two ship here: :data:`FLAT`, a 6510 over flat RAM, and :data:`BANKED`, a synthetic
port-banked 6510 whose port bits page two ROMs and an I/O window over RAM.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from deity_informant_6502.call_layout import ENCODING
from deity_informant_6502.call_layout import STACK as STACK_RANGE
from deity_informant_6502.vm import PcodeMPU

__all__ = ["Machine", "FLAT", "BANKED", "MACHINES", "banked_view", "banked_rom", "banked_map"]

ANY = (0, (1 << PcodeMPU.ADDR_WIDTH) - 1)
STACK = (STACK_RANGE.start, STACK_RANGE[-1])
HW_VECTORS = (PcodeMPU.NMI, ANY[1])

#: The roles every 6502 has: the bytes an instruction fetches and its control reads.
CPU_ROLES = {
    "opcode": ANY,
    "operand": ANY,
    "ptr_indirect": ANY,
    "ret_addr": STACK,
    "hw_vector": HW_VECTORS,
}

#: Each interrupt source's entry-push writer.
PUSHERS = {"irq": "irq_push", "nmi": "nmi_push"}


@dataclass(frozen=True)
class Machine:  # pylint: disable=too-many-instance-attributes
    """A machine as the scenario space sees it.

    Attributes:
      roles: each target role's fetch region ``(lo, hi)``.
      windows: each mapping's windows, one of which a fetched byte must lie in.
      interrupts: the interrupt sources (``irq``, ``nmi``), each adding its push writer.
      port: the bank port's ``(dir, data)`` addresses (None: not banked).
      io: the I/O window ``(lo, hi)`` (None: none).
      view: ``view(bits, addr)``, ``ram``/``rom``/``io`` under effective port bits.
      devices: writers a device adds beside the CPU, by channel.
      device_roles: roles only the CPU writes (device registers).
      rom_vectors: the role a pointer that ROM code reads takes, by the pointer's addresses.
    """

    name: str
    roles: dict = field(default_factory=lambda: dict(CPU_ROLES))
    windows: dict = field(default_factory=lambda: {"flat": (ANY,)})
    interrupts: tuple = ()
    port: tuple = None
    io: tuple = None
    view: object = None
    devices: dict = field(default_factory=dict)
    device_roles: tuple = ()
    rom_vectors: dict = field(default_factory=dict)

    @property
    def mappings(self):
        """The mappings, flat first."""
        return tuple(self.windows)

    @property
    def writers(self):
        """``{writer: channel}`` of the machine's own writers: the interrupt entry pushes,
        BRK's and the devices'."""
        out = {PUSHERS[s]: "sp_rel" for s in self.interrupts}
        out["brk_push"] = "sp_rel"
        out.update(self.devices)
        return out

    @property
    def pushers(self):
        """The writers pushing an interrupt frame asynchronously."""
        return frozenset(PUSHERS[s] for s in self.interrupts)

    def page_view(self, bits, addr):
        """What the CPU sees at ``addr`` under port bits ``bits``: the port registers read as
        a device, a flat machine's every other byte as RAM."""
        if self.port is None:
            return "ram"
        if addr in self.port:
            return "io"
        return self.view(bits, addr)


#: The 6510 over flat RAM: no port banking, no interrupt sources.
FLAT = Machine("flat")

#: The banked machine's port bits: low ROM, high ROM and the I/O window each paged in.
ROM_LO, ROM_HI, IO_ON = 0x01, 0x02, 0x04
PORT_MASK = ROM_LO | ROM_HI | IO_ON
#: What an undriven (input) port data bit reads as.
PULL = 0xFF
#: The banked machine's ROM and I/O windows.
ROM_LO_WINDOW, ROM_HI_WINDOW, IO_WINDOW = (0x8000, 0x9FFF), (0xF000, 0xFFFF), (0xC000, 0xCFFF)
#: Where the banked machine's ROM vectors point: RAM the program places its handlers at.
NMI_HOOK, RESET_ENTRY, IRQ_HOOK = 0x0210, 0xF000, 0x0220
#: The banked machine's ROM routines: an ``RTS``, and ``LDA #$5A; RTS``.
ROM_RTS, ROM_LDA = 0xF000, 0xF001


@lru_cache(maxsize=None)
def banked_view(bits, addr):
    """What the CPU sees at ``addr`` under the banked machine's port bits ``bits``."""
    if ROM_LO_WINDOW[0] <= addr <= ROM_LO_WINDOW[1]:
        return "rom" if bits & ROM_LO else "ram"
    if ROM_HI_WINDOW[0] <= addr <= ROM_HI_WINDOW[1]:
        return "rom" if bits & ROM_HI else "ram"
    if IO_WINDOW[0] <= addr <= IO_WINDOW[1]:
        return "io" if bits & IO_ON else "ram"
    return "ram"


@lru_cache(maxsize=None)
def banked_rom():
    """The banked machine's ROM over the whole address space (zero outside its windows):
    its routines and vectors, a fill elsewhere."""
    rom = np.zeros(0x10000, np.uint8)
    for lo, hi in (ROM_LO_WINDOW, ROM_HI_WINDOW):
        rom[lo : hi + 1] = (np.arange(hi + 1 - lo, dtype=np.int64) * 7 + 3) & 0xFF
    rts = ENCODING["RTS", "impl"]
    rom[ROM_RTS : ROM_RTS + 4] = (rts, ENCODING["LDA", "imm"], 0x5A, rts)
    for at, to in (
        (PcodeMPU.NMI, NMI_HOOK),
        (PcodeMPU.RESET, RESET_ENTRY),
        (PcodeMPU.IRQ, IRQ_HOOK),
    ):
        rom[at : at + 2] = (to & 0xFF, to >> 8)
    return rom.tobytes()


def banked_map():
    """The banked machine's bank map for ``wholeprog.lift(bank=...)``; the configuration
    index is the effective port value ``(data | ~dir) & mask``."""
    codes = {"ram": 0, "rom": 1, "io": 2}
    configs = [
        bytes(codes[banked_view(bits, page << 8)] for page in range(256))
        for bits in range(PORT_MASK + 1)
    ]
    return {
        "dir": BANKED.port[0],
        "data": BANKED.port[1],
        "mask": PORT_MASK,
        "pull": PULL,
        "lut": list(range(PORT_MASK + 1)),
        "configs": configs,
        "rom": banked_rom(),
    }


#: A synthetic port-banked 6510 with IRQ and NMI sources.
BANKED = Machine(
    "banked",
    roles={**CPU_ROLES, "bank_reg": (0x0001, 0x0001)},
    windows={
        "flat": (ANY,),
        "ram_under_rom": (ROM_LO_WINDOW, ROM_HI_WINDOW),
        "ram_under_io": (IO_WINDOW,),
        "rom_vs_ram": (ROM_LO_WINDOW, IO_WINDOW, ROM_HI_WINDOW),
    },
    interrupts=("irq", "nmi"),
    port=(0x0000, 0x0001),
    io=IO_WINDOW,
    view=banked_view,
)

#: The shipped descriptions by name.
MACHINES = {m.name: m for m in (FLAT, BANKED)}

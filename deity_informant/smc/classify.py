"""Classify oracle-observed writes and fetches into scenario cells.

Both oracles feed one :class:`Classifier`: ``write`` records each byte's last writer,
``fetch`` checks a fetched byte against the lift-time image and its writer, ``port_change``
and ``bank`` track the machine's bank map. Events the axes cannot express go to
``unclassified``.
"""

from __future__ import annotations

from jennings.isa import addresses, length, pointer_bytes
from jennings.opcodes import MEM_MODES, OPCODES

from .space import Cell

__all__ = ["Classifier", "insn_reads", "expected_writes", "expected_reads"]

_PUSHERS_MN = frozenset(("PHA", "PHP", "JSR", "BRK"))


def insn_reads(mem, pc, x, sp):
    """``(addr, role)`` of every byte an instruction at ``pc`` fetches or reads as control."""
    op = mem[pc]
    out = [(pc, "opcode")] + [((pc + k) & 0xFFFF, "operand") for k in range(1, length(op))]
    out += [(a, "ptr_indirect") for a in pointer_bytes(mem, pc, x) or ()]
    if OPCODES[op][0] in ("RTS", "RTI"):
        out += [(a, "ret_addr") for a in addresses(mem, pc, x, 0, sp)["stack"][-2:]]
    return out


def expected_writes(mem, pc, x, y, sp, a=None):
    """The addresses an instruction at ``pc`` may store to: its stack pushes, else its data
    address by its addressing form (``a`` needed by a ``SHA``/``TAS`` crossing a page)."""
    mn, mode = OPCODES[mem[pc]]
    if mn in _PUSHERS_MN:
        return set(addresses(mem, pc, x, y, sp)["stack"])
    return set(addresses(mem, pc, x, y, sp, a)["data"]) if mode in MEM_MODES else set()


def expected_reads(mem, pc, x, y, sp, store=False, a=None):
    """The data addresses an instruction at ``pc`` reads (pointer bytes, operand), by its
    addressing form; ``store`` marks a store that does not read its operand. Stack pulls and
    return-address reads are not data reads."""
    mn, mode = OPCODES[mem[pc]]
    out = set(pointer_bytes(mem, pc, x) or ())
    if mode in MEM_MODES and mn not in ("JSR", "JMP") and not store:
        out |= expected_writes(mem, pc, x, y, sp, a)
    return out


class Classifier:
    """Owner map and port state over one run of ``machine``; ``cells`` are the observed
    scenario tuples, ``first`` the call (or the host's ``index``, when set) each was first
    seen at."""

    def __init__(self, base, machine):
        self.base = bytes(base)
        self.machine = machine
        self.vectors = {
            a: role for role, (lo, hi) in machine.rom_vectors.items() for a in range(lo, hi + 1)
        }
        self.owner = {}
        self.port = ("reset", False, -1, "main", None)
        self.lift_bits = None
        self.call = -1
        self.ctx = "main"
        self.cells = set()
        self.first = {}
        self.index = None
        self.unclassified = []

    def start_calls(self, bits=None):
        """End the pre-lift phase: the image and bank bits now are the lift-time state."""
        self.call, self.lift_bits = 0, bits

    def next_call(self):
        self.call += 1

    def write(self, addr, writer, channel, rmw, pc, wview="ram"):
        """Record ``writer`` as the last writer of ``addr`` (``ctl`` marks a call frame)."""
        self.owner[addr] = (writer, channel, rmw, self.call, self.ctx, pc, wview)

    def port_change(self, channel, rmw, pc):
        """An instruction changed the PLA bits."""
        self.port = (channel, rmw, self.call, self.ctx, pc)

    def _timing(self, writer, call, ctx, wpc, pc):
        if writer in self.machine.pushers or ctx in ("irq", "nmi"):
            return "async"
        if call < 0:
            return "pre_lift"
        if call < self.call:
            return "earlier_call"
        return "same_insn" if wpc == pc and ctx == self.ctx else "same_call_earlier"

    def _emit(self, writer, channel, rmw, role, timing, mapping):
        cell = Cell(writer, channel, rmw, role, timing, mapping)
        self.cells.add(cell)
        self.first.setdefault(cell, self.call if self.index is None else self.index)

    def _port_emit(self, role, pc, mapping):
        channel, rmw, call, ctx, wpc = self.port
        self._emit(
            "cpu_port", channel, rmw, role, self._timing("cpu_port", call, ctx, wpc, pc), mapping
        )

    def fetch(self, addr, value, role, pc, fview="ram", from_rom=False):
        """A fetched byte: a cell when it differs from the lift-time image or was written."""
        if self.call < 0:
            return
        if role == "ptr_indirect" and from_rom and addr in self.vectors:
            role = self.vectors[addr]
        if fview != "ram":
            if fview == "io" or value != self.base[addr]:
                self._port_emit(role, pc, "rom_vs_ram")
            return
        o = self.owner.get(addr)
        if o is None:
            if value != self.base[addr]:
                self.unclassified.append(("unowned", addr, role, pc))
            return
        writer, channel, rmw, call, ctx, wpc, wview = o
        if writer == "ctl":
            return
        mapping, io = "flat", self.machine.io
        if wview == "rom":
            mapping = "ram_under_rom"
        elif self.machine.port is not None and io is not None and io[0] <= addr <= io[1]:
            mapping = "ram_under_io"
        self._emit(writer, channel, rmw, role, self._timing(writer, call, ctx, wpc, pc), mapping)

    def bank(self, bits, pc):
        """A decode under ``bits``: a ``bank_reg`` cell when the map left its lift-time state."""
        if self.call >= 0 and bits != self.lift_bits:
            self._port_emit("bank_reg", pc, "flat")

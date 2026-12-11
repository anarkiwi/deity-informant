"""The expectation table: every feasible cell of a machine mapped to its lift outcome or gap.

A cell the lifter reproduces (flat CPU, or banking through the bank map) carries its exact
outcome; one it cannot model carries the reason (interrupts or DMA). Whether an oracle
witnesses it is a separate flag; a cell no oracle reaches is a pure gap.
"""

from __future__ import annotations

from .feasible import decide
from .space import cells

__all__ = [
    "lift_reason",
    "machine_cell",
    "gap_reason",
    "feasible_sids",
    "LIFT_REASONS",
    "GAP_REASONS",
]

LIFT_REASONS = ("lift-no-dma", "lift-no-interrupts")
GAP_REASONS = ("device-no-oracle", "machine-not-synthesized", "placement-not-synthesized")


def _device(machine, cell):
    return cell.writer in machine.devices or cell.role in machine.device_roles


def machine_cell(machine, cell):
    """Whether only a machine oracle can witness ``cell`` (banking, interrupts, devices)."""
    return (
        cell.mapping != "flat"
        or cell.writer == "cpu_port"
        or cell.writer in machine.pushers
        or _device(machine, cell)
        or cell.role in ("bank_reg", *machine.rom_vectors)
        or (cell.role == "hw_vector" and machine.port is not None)
        or cell.timing == "async"
    )


def lift_reason(machine, cell):
    """Why the bank-aware lifter cannot reproduce ``cell``, or ``None`` if it can; a pointer
    ROM code reads is read on its interrupt path."""
    if _device(machine, cell):
        return "lift-no-dma"
    if cell.writer in machine.pushers or cell.timing == "async":
        return "lift-no-interrupts"
    if cell.role in machine.rom_vectors:
        return "lift-no-interrupts"
    return None


def gap_reason(machine, cell, witnessed):
    """Why a cell is unwitnessed, or ``None`` when it is witnessed by some oracle."""
    if witnessed:
        return None
    if _device(machine, cell):
        return "device-no-oracle"
    if machine_cell(machine, cell):
        return "machine-not-synthesized"
    return "placement-not-synthesized"


def feasible_sids(machine):
    """The sids of every feasible cell of ``machine``."""
    return {c.sid for c in cells(machine) if decide(machine, c).feasible}

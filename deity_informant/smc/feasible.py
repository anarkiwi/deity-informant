"""Decide each scenario cell feasible or refuted, each refusal carrying its violated rule.

Constraints: the writer's reachable addresses must meet the role's fetch region under the
mapping; a port writer changes the map, not bytes; the timing must suit the writer kind. A
refuted cell records the first rule it fails.
"""

from __future__ import annotations

from dataclasses import dataclass

from deity_informant_6502.call_layout import BYTE_MAX
from deity_informant_analysis.strided import meet

from .machines import STACK as _STACK

__all__ = ["Verdict", "decide", "refuted_cells"]

_ZP = (0, BYTE_MAX)

_REACH = {"zp": _ZP, "zp_indexed_wrap": _ZP, "sp_rel": _STACK}


@dataclass(frozen=True)
class Verdict:
    """A cell's decision: feasible with no proof, or refuted with the failing rule."""

    feasible: bool
    rule: str = ""


def _region(machine, cell):
    """The role's fetch region inside the mapping's windows (``None`` if they miss)."""
    for w in machine.windows[cell.mapping]:
        r = meet(machine.roles[cell.role], w)
        if r is not None:
            return r
    return None


def _reach(machine, cell):
    if cell.writer in machine.pushers or cell.writer == "brk_push":
        return _STACK
    return _REACH.get(cell.channel, (0x0000, 0xFFFF))


def _place(machine, cell):
    region = _region(machine, cell)
    if region is None:
        return "unbankable-role"
    if cell.role in machine.device_roles and cell.writer != "cpu":
        return "device-reg-cpu-only"
    if cell.writer == "cpu_port":
        want = "flat" if cell.role == "bank_reg" else "rom_vs_ram"
        if cell.mapping != want:
            return "port-changes-map-only"
        return ""
    if cell.mapping == "rom_vs_ram":
        return "fetch-not-from-ram"
    if cell.role == "bank_reg":
        return "bank-reg-port-writer"
    if (cell.writer in machine.pushers or cell.writer == "brk_push") and cell.role != "ret_addr":
        return "push-targets-return"
    return "" if meet(_reach(machine, cell), region) else "disjoint-address"


def _time(machine, cell):
    if cell.writer in machine.pushers:
        return "" if cell.timing == "async" else "interrupt-is-async"
    if cell.timing == "async" and not machine.interrupts and not machine.devices:
        return "no-async-source"
    if cell.writer == "brk_push" and cell.timing == "async":
        return "brk-is-sync"
    if cell.channel == "reset" and cell.timing != "pre_lift":
        return "reset-predates-lift"
    if cell.timing == "same_insn" and not (
        cell.writer == "cpu" and cell.role in ("opcode", "operand")
    ):
        return "same-insn-self-write-only"
    if cell.role == "bank_reg" and cell.timing == "pre_lift":
        return "bank-reg-after-lift"
    return ""


def decide(machine, cell):
    """The :class:`Verdict` for ``cell`` on ``machine``: feasible, or refuted with its rule."""
    rule = _place(machine, cell) or _time(machine, cell)
    return Verdict(not rule, rule)


def refuted_cells(machine, cells):
    """``[(cell, rule)]`` for every refuted cell of ``machine``."""
    return [(c, v.rule) for c in cells for v in (decide(machine, c),) if not v.feasible]

"""Classify a witness program's whole-program lift outcome against the reference.

A flat CPU program's lift runs differentially against ``wholeprog.reference_call``; a banked
program the lifter models is lifted through the bank map from the banked oracle's facts and
checked against its records; any other banked program's outcome is its cells' lift reason.
"""

from __future__ import annotations

from deity_informant_6502.call_layout import unused_stack
from deity_informant_evidence import trace

from deity_informant import wholeprog

from .banked import lift_check
from .expect import lift_reason
from .machines import BANKED
from .space import Cell

IO = (0xC000, 0xC100)

__all__ = ["classify", "parse_cell"]


def _facts(prog):
    calls = [(prog.pcs[e], a) for e, a in prog.calls]
    init = [(prog.labels.get(p, p), a) for p, a in prog.init]

    def driver(s):
        for pc, a in init:
            s.call(pc, a)
        return [s.call(pc, a) for pc, a in calls]

    return trace.collect(prog.image, driver)


def _machine_outcome(prog, max_cycles):
    reasons = {lift_reason(BANKED, parse_cell(sid)) for sid in prog.sids}
    reasons.discard(None)
    if reasons:
        return next(r for r in ("lift-no-dma", "lift-no-interrupts") if r in reasons), 0
    image, _, calls = prog.wit.oracle_calls()
    bad, lifted, _, _ = lift_check(image, calls, max_cycles=max_cycles)
    deopts = sum(lifted.deopts.values())
    if bad is not None:
        return ("not_runnable" if bad[1] == "halted" else "inexact"), deopts
    return ("exact_deopt" if deopts else "exact_nodeopt"), deopts


def parse_cell(sid):
    """The :class:`Cell` whose ``sid`` is ``sid``."""
    writer, channel, role, timing, mapping = sid.split(".")
    rmw = channel.endswith("_rmw")
    return Cell(writer, channel[:-4] if rmw else channel, rmw, role, timing, mapping)


def classify(prog, max_cycles=2_000_000):
    """``(outcome, deopts)`` for ``prog``."""
    if getattr(prog, "oracle", "cpu") == "banked":
        return _machine_outcome(prog, max_cycles)
    image = bytearray(prog.image)
    for p, a in prog.init:
        wholeprog.reference_call(image, prog.labels.get(p, p), a=a, volatile=[IO])
    facts = _facts(prog)
    lifted = wholeprog.lift(image, prog.pcs, [IO], facts)
    m1, m2 = bytearray(image), bytearray(image)
    s1 = s2 = {"reg": None, "cycles": 0}
    for e, a in prog.calls:
        kw = {"log": True, "synth": True, "max_cycles": max_cycles}
        r = wholeprog.reference_call(m1, prog.pcs[e], a=a, volatile=[IO], clocked=False, **kw, **s1)
        if r["halt"] != "return":
            return "not_runnable", sum(lifted.deopts.values())
        o = lifted.call(m2, e, a=a, **kw, **s2)
        for k in ("log", "reg", "pc", "halt"):
            if r[k] != o[k]:
                return "inexact", sum(lifted.deopts.values())
        unused = unused_stack(r["reg"])
        if m1[: unused.start] != m2[: unused.start] or m1[unused.stop :] != m2[unused.stop :]:
            return "inexact", sum(lifted.deopts.values())
        s1 = {"reg": list(r["reg"]), "cycles": r["cycles"]}
        s2 = {"reg": list(o["reg"]), "cycles": r["cycles"]}
    deopts = sum(lifted.deopts.values())
    return ("exact_deopt" if deopts else "exact_nodeopt"), deopts

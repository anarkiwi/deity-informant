"""Progressively generate oracle-labelled witness programs covering the feasible cells.

Targeted gadgets synthesize a writer (a store of the given channel), a reader (code, a
pointer, or a clobbered return) and a timing harness; the oracle labels what each exhibits.
Seeded fuzzing mutates SMC-heavy random programs and composition combines witnesses. A
program is kept only when it adds a new tuple; generation is deterministic.
"""

from __future__ import annotations

import random

from deity_informant_6502.call_layout import ENCODING, RETURN_BIAS, return_slots
from tqdm import tqdm

from .asm import assemble
from .expect import feasible_sids
from .gadgets import witness
from .machines import MACHINES
from .oracle import run_cpu
from .witnesses import witnesses as machine_witnesses

__all__ = ["Program", "MachineProgram", "targeted", "fuzz", "banked", "generate", "coverage"]

ORG = 0x1000


class Program:
    """A CPU witness: source, entries, calls, init and the jennings-oracle label."""

    oracle = "cpu"

    def __init__(self, name, source, entries, calls, init=()):
        self.name = name
        self.source = source
        self.entries = list(entries)
        self.calls = [tuple(c) for c in calls]
        self.init = [tuple(c) for c in init]
        self.image, self.labels = assemble(source)
        self.pcs = [self.labels[e] for e in entries]
        self.run = run_cpu(
            self.image, self.pcs, self.calls, [(self.labels.get(p, p), a) for p, a in self.init]
        )
        self.cells = self.run.cells if self.run.returned else set()

    @property
    def sids(self):
        return {c.sid for c in self.cells}

    def to_dict(self):
        return {
            "name": self.name,
            "oracle": self.oracle,
            "source": self.source,
            "entries": self.entries,
            "calls": self.calls,
            "init": self.init,
            "cells": sorted(self.sids),
        }


class MachineProgram:
    """A banked witness (the banked oracle), wrapping a :class:`.witnesses.MachineWitness`."""

    oracle = "banked"

    def __init__(self, wit):
        self.wit = wit
        self.name = "banked.%s" % wit.name
        run = wit.run()
        self.cells = run.cells if run.returned else set()
        self.returned = run.returned

    @property
    def sids(self):
        return {c.sid for c in self.cells}

    def to_dict(self):
        return {
            "name": self.name,
            "oracle": self.oracle,
            "source": self.wit.source,
            "cells": sorted(self.sids),
        }


_PATCH_OPCODE = """
entry:  LDA #$60
        STA r_op
r_op:   LDA #$11
        STA $C000
        RTS
"""

_PATCH_OPERAND = """
entry:  LDA #$2A
        STA r_imm+1
r_imm:  LDA #$11
        STA $C000
        RTS
"""

_PATCH_ZP = """
entry:  LDA #$EA
        STA r_op
        JMP r_op
r_op:   .org $0040
        LDA #$11
        STA $C000
        RTS
"""

_PATCH_PTR = """
entry:  LDA #lo(targ)
        STA $F0
        LDA #hi(targ)
        STA $F1
        LDY #$00
        LDA ($F0),Y
        STA $C000
        RTS
targ:   .byte $42
"""

_PATCH_PTR_IND = """
entry:  LDA #lo(targ)
        STA ptr
        LDA #hi(targ)
        STA ptr+1
        JMP (ptr)
targ:   LDA #$42
        STA $C000
        RTS
ptr:    .byte $00,$00
"""

_RMW_OPERAND = """
entry:  INC r_op+1
r_op:   LDA #$10
        STA $C000
        RTS
"""

_LO, _HI = return_slots(0)
_RET_ADDR = f"""
entry:  JSR sub
        STA $C000
        RTS
sub:    TSX
        LDA #lo(dest-{RETURN_BIAS})
        STA ${_LO:04X},X
        LDA #hi(dest-{RETURN_BIAS})
        STA ${_HI:04X},X
        RTS
dest:   LDA #$77
        STA $C001
        RTS
"""

_TARGETS = [
    ("patch_opcode", _PATCH_OPCODE, ["entry"], [(0, 0)] * 2),
    ("patch_operand", _PATCH_OPERAND, ["entry"], [(0, 0)] * 2),
    ("patch_zp_code", _PATCH_ZP, ["entry"], [(0, 0)] * 2),
    ("patch_ptr_indy", _PATCH_PTR, ["entry"], [(0, 0)] * 2),
    ("patch_ptr_jmpind", _PATCH_PTR_IND, ["entry"], [(0, 0)] * 2),
    ("rmw_operand", _RMW_OPERAND, ["entry"], [(0, 0)] * 2),
    ("ret_addr", _RET_ADDR, ["entry"], [(0, 0)] * 2),
]


_CHANNELS = (
    "zp",
    "zp_indexed_wrap",
    "abs",
    "abs_indexed",
    "indirect",
    "unstable_high",
    "zp_rmw",
    "abs_rmw",
    "abs_indexed_rmw",
    "zp_indexed_wrap_rmw",
    "indirect_rmw",
)
_ROLES = ("opcode", "operand", "ptr_indirect", "ret_addr")
_TIMINGS = ("same_call_earlier", "earlier_call", "pre_lift", "same_insn")


def _built(specs):
    """The :class:`Program` of each ``(name, source, entries, calls[, init])`` in ``specs``
    the oracle can run."""
    out = []
    for spec in specs:
        try:
            out.append(Program(*spec))
        except Exception:  # pylint: disable=broad-exception-caught
            continue
    return out


def synthesized(progress=False):
    """Parametric witnesses over every (channel, role, timing) the synthesizer can express."""
    combos = [(c, r, t) for c in _CHANNELS for r in _ROLES for t in _TIMINGS]
    specs = (
        ("%s.%s.%s" % combo, *spec)
        for combo in tqdm(combos, disable=not progress, desc="synth")
        if (spec := witness(*combo)) is not None
    )
    return _built(specs)


def targeted(progress=False):
    """Deterministic targeted witnesses, one per writer/role/timing family."""
    return _built(tqdm(_TARGETS, disable=not progress, desc="targeted"))


def _rand_prog(rng, n):
    """A random SMC-heavy straight-line program body ending in RTS."""
    lines = ["entry:"]
    for i in range(n):
        kind = rng.choice(["imm", "op", "inc_zp", "inc_abs", "io", "ptr", "absx"])
        tag = "s%d" % i
        if kind == "imm":
            lines += [
                "        LDA #$%02X" % rng.randint(0, 255),
                "        STA %s+1" % tag,
                "%s:  LDA #$00" % tag,
            ]
        elif kind == "op":
            lines += [
                "        LDA #$%02X"
                % rng.choice(
                    [
                        ENCODING["NOP", "impl"],
                        ENCODING["CLC", "impl"],
                        ENCODING["SEC", "impl"],
                        ENCODING["LDA", "imm"],
                    ]
                ),
                "        STA %s" % tag,
                "%s:  NOP" % tag,
            ]
        elif kind == "inc_zp":
            lines += ["        INC $%02X" % rng.randint(0xE0, 0xFF)]
        elif kind == "inc_abs":
            lines += ["        INC %s+1" % tag, "%s:  LDA #$00" % tag]
        elif kind == "io":
            lines += [
                "        LDA #$%02X" % rng.randint(0, 255),
                "        STA $C0%02X" % rng.randint(0, 15),
            ]
        elif kind == "absx":
            lines += [
                "        LDX #$%02X" % rng.randint(0, 3),
                "        LDA #$%02X" % rng.randint(0, 255),
                "        STA %s,X" % tag,
                "%s:  NOP" % tag,
                "        NOP",
                "        NOP",
                "        NOP",
            ]
        else:
            lines += [
                "        LDA #$%02X" % rng.randint(0, 255),
                "        STA $%02X" % rng.randint(0xE0, 0xFF),
            ]
    lines += ["        RTS"]
    return "\n".join(lines)


def fuzz(seed=0, rounds=300, length=6, progress=False):
    """Seeded SMC-heavy random programs; those the oracle can run become witnesses."""
    rng = random.Random(seed)
    return _built(
        ("fuzz%04d" % i, _rand_prog(rng, length), ["entry"], [(0, 0), (0, 1)])
        for i in tqdm(range(rounds), disable=not progress, desc="fuzz")
    )


def banked(progress=False):
    """The banked witnesses labelled by the banked oracle, those that return."""
    out = []
    for wit in tqdm(machine_witnesses(), disable=not progress, desc="machine"):
        prog = MachineProgram(wit)
        if prog.returned:
            out.append(prog)
    return out


def applies(prog, machine):
    """Whether ``prog``'s oracle labels a run of ``machine``: a flat CPU program runs on every
    machine, a banked witness on the banked one."""
    return prog.oracle == "cpu" or machine.port is not None


def coverage(programs, machine=None):
    """``(covered_sids, feasible_sids)`` of ``programs`` on ``machine`` (None: every shipped
    machine)."""
    machines = list(MACHINES.values()) if machine is None else [machine]
    feasible, covered = set(), set()
    for m in machines:
        feasible |= feasible_sids(m)
        for p in programs:
            if applies(p, m):
                covered |= p.sids
    return covered, feasible


def generate(seed=0, fuzz_rounds=400, progress=False):
    """Synthesis, fuzz and banked witnesses to a coverage fixpoint: the kept programs, the
    sids they cover and every shipped machine's feasible sids."""
    feasible = coverage([])[1]
    covered = set()
    kept = []
    pool = (
        synthesized(progress)
        + targeted(progress)
        + fuzz(seed, fuzz_rounds, progress=progress)
        + banked(progress)
    )
    for prog in pool:
        gained = prog.sids - covered
        if gained:
            covered |= prog.sids
            kept.append(prog)
    return kept, covered, feasible

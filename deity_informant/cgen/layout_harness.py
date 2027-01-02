"""The layout check of a 6502 translation: its C against the reference interpreter."""

import ctypes
from pathlib import Path

import numpy as np
from deity_informant_6502.call_layout import STACK
from deity_informant_6502.isa import MODE_LEN, OPCODES, lift
from deity_informant_6502.vm import PcodeVM, run_sub
from deity_informant_analysis import masks

from .. import layout_check
from . import harness

#: The one address space of an unbanked 6502 program.
KEY = ("m", 0)
SIZE = 0x10000


class Traced(PcodeVM):
    """Report instruction fetches and data accesses to a trace. The return addresses a call
    pushes are control state and are not reported."""

    __slots__ = ("trace",)

    def __init__(self, image, trace=None):
        super().__init__(image)
        self.trace = trace
        self.dummies = False

    def step(self, pc, cache, lifter):
        if self.trace is not None:
            for i in range(MODE_LEN[OPCODES[self.mem[pc]][1]]):
                self.trace.fetch(KEY, (pc + i) & 0xFFFF)
        return super().step(pc, cache, lifter)

    def _rd(self, addr, sz):
        if self.trace is not None:
            for i in range(sz):
                self.trace.load(KEY, (addr + i) & 0xFFFF)
        return super()._rd(addr, sz)

    def _wr(self, addr, val, sz):
        if self.trace is not None:
            for i in range(sz):
                self.trace.store(KEY, (addr + i) & 0xFFFF)
        super()._wr(addr, val, sz)

    def call(self, pc, a):
        """Run the subroutine at ``pc`` with A set to ``a`` and SP to $FF."""
        self.reg = harness.entry_regs(a)
        run_sub(self, pc, {}, lift)


def _mask(spans):
    return masks.mask(((lo, lo + n) for lo, n in spans), size=SIZE)


def program(unit, info, label, volatile):
    """The :class:`.layout_check.Program` of the translation written at ``unit`` with the
    header of start state ``label``, from ``info["places"]``. The stack page is claimed as
    written before read, which certification requires of it."""
    stated = info["places"]
    device = masks.mask(volatile, size=SIZE)
    code = _mask(stated["code"])
    accesses = stated["accesses"] or {"read": (), "written": ()}
    read, written = _mask(accesses["read"]), _mask(accesses["written"])
    read[STACK.start : STACK.stop] = written[STACK.start : STACK.stop] = True
    return layout_check.Program(
        units=[unit],
        table=unit,
        places=[layout_check.Place(e, i, *KEY, a, n, s) for e, i, a, n, s in stated["rows"][label]],
        filler=[layout_check.Filler(*row) for row in stated["filler"][label]],
        spaces={KEY: SIZE},
        claims={
            KEY: layout_check.claims(
                SIZE,
                code=code,
                device=device,
                read=read,
                written=written,
            )
        },
        code={KEY: code},
        device={KEY: device},
        exempt=dict.fromkeys(stated["derived"], "derived"),
        host=[harness.HARNESS],
    )


def check(work, c, header, info, image, pcs, calls, volatile, *, label=None, init=None):
    """The :class:`.layout_check.Report` of ``c`` with the ``header`` of start state ``label``.

    ``calls`` ``[(name, a)]`` are made of the C and of the reference at ``pcs[name]``. The
    reference runs ``init`` before the first comparison, as the header holds what it leaves.
    """
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    unit = work / "unit.c"
    unit.write_text(c, encoding="utf-8")
    (work / _included(c)).write_text(header, encoding="utf-8")

    def drive(lib, trace):
        logs = harness._bind(lib, image, ())
        fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name in pcs}
        vm = Traced(image)
        for name, a in calls:
            if name == init:
                vm.call(pcs[name], a)
        vm.trace = trace
        yield layout_check.Boundary({KEY: np.frombuffer(vm.mem, np.uint8)}, "start")
        for n, (name, a) in enumerate(calls):
            trace.call()
            k, _ = harness._made(lib, fns, logs, (name, a), {init}, info["status"])
            if k >= 0:
                raise layout_check.LayoutError(f"call {n} of {name} traps with {k}")
            if name != init:
                vm.call(pcs[name], a)
            yield layout_check.Boundary({KEY: np.frombuffer(vm.mem, np.uint8)}, f"{name} {n}")

    return layout_check.check(program(unit, info, label, volatile), drive, work)


def _included(c):
    """The name of the header the translation includes."""
    line = next(line for line in c.splitlines() if line.startswith('#include "'))
    return line.split('"')[1]

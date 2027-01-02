"""The layout check of a flat program: its C against the interpreter of its instructions."""

import ctypes
from pathlib import Path

from deity_informant_emitc import emit
import numpy as np

from . import layout_check
from .portable_mlir import address_type
from .portable_replay import _BRIDGE, _Native

#: The address space of a flat program's RAM.
KEY = ("m", 0)


def _device(program):
    device = np.zeros(program.modulus, bool)
    for low, high in program.volatile:
        device[low:high] = True
    return device


def described(program, unit):
    """The :class:`.layout_check.Program` of a flat program's C written at ``unit``: the RAM
    is one array the host loads, and the register file has no address."""
    device = _device(program)
    code = np.zeros(program.modulus, bool)
    for pc, variants in program.blocks.items():
        for block in variants:
            code[(pc + np.arange(len(block.code))) % program.modulus] = True
    host = Path(unit).with_name("host.c")
    bridge = _BRIDGE.replace("ADDRESS", f"uint{address_type(program)[1:]}_t")
    host.write_text("#include <stdint.h>\n" + bridge, encoding="utf-8")
    none = np.zeros(program.modulus, bool)
    return layout_check.Program(
        units=[unit],
        table=unit,
        places=[layout_check.Place("ram", 0, *KEY, 0, program.size)],
        spaces={KEY: program.modulus},
        claims={
            KEY: layout_check.claims(
                program.modulus, code=none, device=device, read=none, written=none
            )
        },
        code={KEY: code},
        device={KEY: device},
        exempt={"regs": "state"},
        host=[host],
    )


def check(program, runs, work):
    """The :class:`.layout_check.Report` of ``program``'s current variants over ``runs``.

    A run is ``(memory, registers, entry, stop, options)`` with the options of
    :meth:`.portable.Program.run`. The host loads each run's memory, so that is compared before
    the run as well as what the run leaves.
    """
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    unit = work / "program.c"
    unit.write_text(emit(program.mlir()).source, encoding="utf-8")

    def drive(lib, trace):
        runner = _Native(program, lib)

        def observe(_site, access, address, _value):
            if access is None or access.role == "port":
                return
            if access.direction == "fetch":
                trace.fetch(KEY, address)
            elif not program.device(address):
                (trace.load if access.direction == "read" else trace.store)(KEY, address)

        def image(memory):
            full = np.zeros(program.modulus, np.uint8)
            full[: program.size] = np.frombuffer(memory, np.uint8)
            return {KEY: full}

        for n, (memory, registers, entry, stop, options) in enumerate(runs):
            ctypes.memmove(runner.memory, bytes(memory), len(memory))
            if not n:
                yield layout_check.Boundary(image(memory), "start")
            trace.call()
            runner.run(memory, registers, entry, stop, **options)
            want = program.run(memory, registers, entry, stop, observe=observe, **options)
            yield layout_check.Boundary(image(want.memory), f"run {n}")

    return layout_check.check(described(program, unit), drive, work)

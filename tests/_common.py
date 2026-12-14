"""Shared test helpers: image builders, register load, P-register unpack and one-step runs.

Not collected by pytest (no ``test_`` prefix); imported as ``import _common as H``
(``tests/`` is on ``sys.path`` via the conftest path insert).
"""

import contextlib
import fcntl

import numpy as np
from cloudchaymber.vm import PcodeVM

from deity_informant import lift
from deity_informant.lifter import STATUS_BITS, pack_status, unpack_status

PC = 0x0800  # a code address clear of zero page / I/O for single-step fuzzing


def image(prog, org=0x1000, data=None):
    """A zeroed address-space image with ``prog`` at ``org`` and optional ``data`` cells."""
    m = bytearray(0x10000)
    m[org : org + len(prog)] = prog
    for a, v in (data or {}).items():
        m[a] = v
    return m


def flags(p):
    """Unpack a P byte to ``(C, Z, I, D, V, N)``."""
    return tuple(unpack_status(p, {}).values())


def mk_p(rng):
    """Random P byte with D forced 0 (decimal mode is the decimal tests') and bit 5 set."""
    reg = dict(zip((i for i, _ in STATUS_BITS), rng.integers(0, 2, 6).tolist()))
    return pack_status(reg | {11: 0}, 0x20)


def load_regs(vm, a=0, x=0, y=0, sp=0xFF, p=0x20):
    """Load A/X/Y/SP and the six flag registers into ``vm`` from a P byte."""
    r = vm.reg
    r[0], r[1], r[2], r[3] = a, x, y, sp
    unpack_status(p, r)


def step(mem, pc, **regs):
    """A non-volatile ``PcodeVM`` over ``mem`` after one instruction at ``pc`` from ``regs``."""
    vm = PcodeVM(mem)
    load_regs(vm, **regs)
    vm.step(pc, {}, lift)
    return vm


def arch_state(vm):
    """Architectural state ``(A, X, Y, SP, C, Z, I, D, V, N)`` from ``vm``."""
    r = vm.reg
    return (r[0], r[1], r[2], r[3], r[8], r[9], r[10], r[11], r[13], r[14])


def striped_ram():
    """A RAM fill as hardware leaves it never written: each 16 KiB quarter alternately 0x00 and
    0xFF, striped with four opposite bytes every eight from offset 2."""
    x = np.arange(0x10000)
    return (((((x + 2) >> 2) ^ (x >> 14)) & 1) * 0xFF).astype(np.uint8).tobytes()


@contextlib.contextmanager
def locked(tmp_path_factory):
    """An exclusive lock shared by the xdist workers, for building or pulling images."""
    with open(tmp_path_factory.getbasetemp().parent / "docker.lock", "w", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield

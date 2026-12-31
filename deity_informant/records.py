"""Machine call records in the packed layout ``Program.check`` reads (``docs/records.md``).

A host records each init and call of a run as a dict ``{"phase", "halt", "reg", "log",
"ram"}``; :func:`pack` packs them into :class:`Records`, :func:`unpack` restores them and
:func:`check` replays them against a lifted program.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np
from deity_informant_6502.call_layout import DATA, INITIAL
from deity_informant_6502.isa import pack_status, unpack_status
from deity_informant_6502.vm import PcodeMPU

__all__ = [
    "PHASES",
    "HALTS",
    "NESTED",
    "START",
    "Records",
    "pack",
    "unpack",
    "first_call",
    "starts",
    "nested",
    "check",
]

#: A record's phase code (``meta`` byte 0).
PHASES = (None, "init", "call")
#: A record's halt code (``meta`` byte 1).
HALTS = ("return", "cycles", "jam")
#: One interrupt taken inside a record (``Program.check``'s ``nested``, 20 bytes).
NESTED = np.dtype(
    [("record", "<u4"), ("icount", "<u4"), ("pos", "<u4"), ("entry", "<u2")]
    + [(r, "u1") for r in ("a", "x", "y", "sp", "p", "depth")]
)
#: One record entered as an interrupt (``Program.check``'s ``starts``, 7 bytes).
START = np.dtype([("entry", "<u2")] + [(r, "u1") for r in ("a", "x", "y", "sp", "p")])
_LOG = np.dtype([("addr", "<u2"), ("value", "u1"), ("write", "u1")])


class Records(NamedTuple):
    """A run's packed records, one byte string per field.

    Attributes:
      origin: the initial RAM the first record starts from.
      meta: 7 bytes per record: phase, halt, A, X, Y, SP and P after it.
      log: 4 bytes per I/O access: address (little-endian), value, 1 for a write.
      log_end: per record, one past its last access in ``log`` (u64, little-endian).
      idx: the address (u16) of each RAM byte a record changed, by record.
      vals: the value each byte of ``idx`` holds after its record.
      delta_end: per record, one past its last change in ``idx`` (u64).
    """

    origin: bytes
    meta: bytes
    log: bytes
    log_end: bytes
    idx: bytes
    vals: bytes
    delta_end: bytes


def pack(origin, records):
    """The :class:`Records` of ``records`` (dicts with ``phase``, ``halt``, ``reg`` a
    ``Program.call`` register file, ``log`` ``[(addr, value, write)]`` and ``ram`` the memory
    after the record) run from RAM ``origin``."""
    origin = bytes(origin)
    prev = np.frombuffer(origin, np.uint8)
    meta, ends, dends = [], [], []
    logs, idx, vals = bytearray(), bytearray(), bytearray()
    for rec in records:
        r = rec["reg"]
        meta.append(
            (
                PHASES.index(rec["phase"]),
                HALTS.index(rec["halt"]),
                *(r[i] for i in DATA),
                pack_status(r, PcodeMPU.UNUSED),
            )
        )
        logs.extend(np.fromiter(map(tuple, rec["log"]), _LOG))
        ends.append(len(logs) // _LOG.itemsize)
        ram = np.frombuffer(bytes(rec["ram"]), np.uint8)
        changed = np.flatnonzero(ram != prev).astype("<u2")
        idx.extend(changed)
        vals.extend(ram[changed])
        dends.append(len(vals))
        prev = ram
    return Records(
        origin,
        np.array(meta, np.uint8).tobytes(),
        bytes(logs),
        np.array(ends, "<u8").tobytes(),
        bytes(idx),
        bytes(vals),
        np.array(dends, "<u8").tobytes(),
    )


def unpack(records):
    """The record dicts :func:`pack` packed into ``records``."""
    meta = np.frombuffer(records.meta, np.uint8).reshape(-1, 7)
    log = np.frombuffer(records.log, _LOG)
    log_end = np.frombuffer(records.log_end, "<u8").astype(np.int64)
    idx = np.frombuffer(records.idx, "<u2")
    vals = np.frombuffer(records.vals, np.uint8)
    delta_end = np.frombuffer(records.delta_end, "<u8").astype(np.int64)
    ram = np.frombuffer(records.origin, np.uint8).copy()
    out, lo, dlo = [], 0, 0
    for k, m in enumerate(meta.tolist()):
        d = slice(dlo, int(delta_end[k]))
        ram[idx[d]] = vals[d]
        entries = log[lo : int(log_end[k])]
        reg = list(INITIAL)
        for index, value in zip(DATA, m[2:6], strict=True):
            reg[index] = value
        out.append(
            {
                "phase": PHASES[m[0]],
                "halt": HALTS[m[1]],
                "reg": unpack_status(m[6], reg),
                "log": [(int(a), int(v), bool(w)) for a, v, w in entries.tolist()],
                "ram": ram.tobytes(),
            }
        )
        lo, dlo = int(log_end[k]), int(delta_end[k])
    return out


def first_call(records):
    """The index of the first call record of ``records`` (the inits come first)."""
    meta = np.frombuffer(records.meta, np.uint8).reshape(-1, 7)
    return int(np.count_nonzero(meta[:, 0] != PHASES.index("call")))


def starts(rows):
    """``Program.check``'s ``starts`` bytes of ``rows`` ``[(entry, a, x, y, sp, p)]``."""
    return np.fromiter(map(tuple, rows), START).tobytes()


def nested(rows):
    """``Program.check``'s ``nested`` bytes of ``rows`` ``[(record, icount, pos, entry, a, x,
    y, sp, p, depth)]``, ``entry`` an index into the program's entries."""
    return np.fromiter(map(tuple, rows), NESTED).tobytes()


def check(prog, image, reg, records, port=None, max_cycles=2_000_000, accs=(), ret=None):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    """``Program.check`` of ``prog``'s entry 0 from ``image`` and register file ``reg`` against
    the call records of ``records``, with A from ``accs`` and ``ret`` as ``Program.call``:
    ``[call, *mismatch]`` of the first call the lift differs in, or None."""
    accs = bytes(a & 0xFF for a in accs)
    bad, _ = prog.check(
        bytearray(image), list(reg), records, first_call(records), port, max_cycles, accs, ret
    )
    return bad

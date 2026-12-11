"""Address masks: boolean arrays over the 64K address space and the runs of True in them."""

from __future__ import annotations

import numpy as np
from jennings.coverage import facts as jfacts

#: The size of the 6502's address space.
SPACE = 0x10000


def runs(bits):
    """``[(start, length)]`` of the runs of True in ``bits``."""
    return [(lo, hi + 1 - lo) for lo, hi in jfacts.runs(bits)]


def hull(bits):
    """``(lo, hi)``, ``hi`` exclusive: the least span holding every True of ``bits``, ``(0, 0)``
    when there is none."""
    at = np.flatnonzero(bits)
    return (int(at[0]), int(at[-1]) + 1) if len(at) else (0, 0)


def within(addr, spans):
    """Whether ``addr`` lies in one of ``spans`` (``[(lo, hi)]``, ``hi`` exclusive)."""
    return any(lo <= addr < hi for lo, hi in spans)


def mask(spans=(), closed=False, at=(), out=None):
    """``out`` (a new mask when None) with the bytes of ``spans`` (``[(lo, hi)]``, ``hi``
    exclusive, inclusive when ``closed``) and the addresses ``at`` set."""
    out = np.zeros(SPACE, dtype=bool) if out is None else out
    for lo, hi in spans:
        out[lo : hi + closed] = True
    out[at if isinstance(at, np.ndarray) else np.fromiter(at, np.int64)] = True
    return out

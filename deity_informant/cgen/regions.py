"""Memory ranges, pointer pairs and immutable byte values used by SSA analysis."""

from __future__ import annotations

import numpy as np
from deity_informant_6502.call_layout import STACK
from deity_informant_analysis import masks
from deity_informant_analysis.flow import graph as cfg

from .. import _native

#: Widest address interval treated as bounded; wider accesses are of unknown address.
BOUNDED = 0x200


def code_bytes(image, starts, opcodes=None):
    """The instruction bytes of the instructions at ``starts``, each the opcode ``image`` holds
    or those ``opcodes`` (``{pc: opcodes}``) gives it, as a boolean array."""
    at = np.zeros(0x10000, dtype=bool)
    at[list(starts)] = True
    return cfg.instruction_bytes(image, at, opcodes)


def pointer_pairs(image, starts):
    """``{lo: hi}`` of the byte pairs instructions use as addresses: the lift's
    (``di_lift::analysis::pointer_pairs``: the zero-page pointers of ``(zp),Y``/``(zp,X)``,
    ``JMP (ind)`` vectors, the ``BRK`` vector and three-byte operands) and page-1 pairs."""
    pairs = {p: p + 1 for p in STACK[:-1]}
    pairs.update(_native.pointer_pairs(bytes(image), sorted(int(pc) for pc in starts)))
    return pairs


def _covers(bits, lo, hi):
    """Whether ``[lo, hi]`` is narrower than ``BOUNDED`` and every byte of it set in ``bits``."""
    return hi - lo < BOUNDED and bool(bits[lo : hi + 1].all())


def union(runs):
    """Sorted disjoint half-open spans covering exactly the input runs."""
    out = []
    for a, b in sorted(runs):
        _join(out, a, b)
    return out


def _join(out, a, b):
    """Append ``[a, b)`` to the sorted disjoint spans ``out``, merged with the last it meets."""
    if out and out[-1][1] >= a:
        out[-1] = (out[-1][0], max(out[-1][1], b))
    else:
        out.append((a, b))


class Memory:
    """Lift-time bounds for physical address ranges."""

    def __init__(
        self,
        image,
        code,
        volatile,
        loaded,
        sensitive=(),
        pairs=None,
        tables=None,
        written=(),
        patched=None,
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self.image, self.code, self.pairs = bytes(image), code, pairs or {}
        self.written = list(written)
        self.io = masks.mask(volatile, size=65536)
        self.vol = self.io.copy()
        self.loaded, self.sensitive = loaded, sorted(sensitive)
        self.constant = code if tables is None else code | tables
        self.code_span = masks.hull(self.constant if patched is None else self.constant | patched)

    def moves(self, addr, origin=False):
        """Whether ``addr`` moves with the loaded image when it is relocated: a byte of it, or
        (``origin``, a region's origin) its end too, where a region run on past it starts."""
        return self.loaded[0] <= addr < self.loaded[1] + origin

    def hull(self, lo, hi):
        """The hull of the bytes in ``[lo, hi]`` when every one is constant (code, or a table
        the lift read as constant), else the full byte range."""
        if hi - lo < 0x100 and self.constant[lo : hi + 1].all():
            b = np.frombuffer(self.image, np.uint8)[lo : hi + 1]
            return int(b.min()), int(b.max())
        return 0, 255

    def hull_at(self, at):
        """The hull of the bytes at addresses ``at`` when every one is constant, else the full
        byte range."""
        at = np.asarray(at) & 0xFFFF
        if self.constant[at].all():
            b = np.frombuffer(self.image, np.uint8)[at]
            return int(b.min()), int(b.max())
        return 0, 255

    def is_volatile(self, lo, hi):
        """Whether an I/O call in ``[lo, hi]`` reaches devices alone."""
        return _covers(self.io, lo, hi)

    def sensitive_in(self, lo, hi):
        """Whether a read-sensitive address lies in ``[lo, hi]``."""
        return any(lo <= a <= hi for a in self.sensitive)

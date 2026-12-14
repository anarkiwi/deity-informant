"""Start states a caller gives the C generator: each a label, its 64 KiB memory, the volatile
accesses to replay before the first call, and the addresses the run that left it stored to
(docs/cgen.md, *Init*)."""

from dataclasses import dataclass

import numpy as np
from cloudchaymber import masks


@dataclass(frozen=True)
class State:
    """One start state: ``label`` names its header, ``memory`` its 64 KiB, ``io`` the
    volatile accesses ``(addr, value, write)`` to replay first, in order, and ``stored`` the
    addresses written to leave it (None: those where it differs from the image)."""

    label: object
    memory: bytes
    io: tuple = ()
    stored: tuple | None = None


@dataclass
class Starts:
    """The start states together: ``states[i]`` the memory and ``io[i]`` the replay, the
    first ``len(labels)`` with a header each; ``free`` the addresses written outside the stack
    page and the volatile ranges (``kept``), ascending."""

    labels: list
    states: np.ndarray
    io: list
    free: np.ndarray
    kept: np.ndarray

    @property
    def mask(self):
        """The free bytes, as a boolean array."""
        return masks.mask(at=self.free)

    def values(self):
        """``{addr: [values]}``: the value each free byte holds in each state, in order."""
        held = self.states[:, self.free]
        return {int(a): held[:, i].tolist() for i, a in enumerate(self.free)}

    def same(self):
        """The free bytes holding one value in every state, ascending."""
        held = self.states[:, self.free]
        return self.free[(held == held[:1]).all(axis=0)]

    def with_states(self, states):
        """These with the 64 KiB images ``states`` besides (no header, nothing replayed):
        their free bytes and those where one of them differs from the first state."""
        if len(states) == 0:
            return self
        extra = np.stack([np.frombuffer(bytes(s), np.uint8)[:0x10000] for s in states])
        free = self.mask
        free[(extra != self.states[0]).any(axis=0)] = True
        free &= self.kept
        return Starts(
            self.labels,
            np.concatenate([self.states, extra]),
            [*self.io, *([] for _ in extra)],
            np.flatnonzero(free),
            self.kept,
        )


def gather(image, states, volatile):
    """The :class:`Starts` of ``states`` (:class:`State`) lifted from over ``image``, outside
    the stack page and the ``volatile`` ranges."""
    labels = [s.label for s in states]
    if len(set(labels)) != len(labels):
        raise ValueError(f"start states: labels repeat: {labels}")
    kept = ~masks.mask([(0x100, 0x200), *volatile])
    if any(len(bytes(s.memory)) < 0x10000 for s in states):
        raise ValueError("start states: each memory is 64 KiB")
    mem = np.stack([np.frombuffer(bytes(s.memory), np.uint8)[:0x10000] for s in states])
    base = np.frombuffer(bytes(image), np.uint8)[:0x10000]
    stored = np.zeros(0x10000, dtype=bool)
    for s, m in zip(states, mem):
        if s.stored is None:
            stored |= m != base
        else:
            stored[np.asarray(s.stored, dtype=np.int64)] = True
    io = [[(int(x), int(v), bool(w)) for x, v, w in s.io] for s in states]
    return Starts(labels, mem, io, np.flatnonzero(stored & kept), kept)

"""Common update forms of the state recovered by :mod:`playloop`."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import gcd

from . import playloop


@dataclass(frozen=True)
class Pattern:
    """A state update and its uses. Addresses refer to the low byte of a word.

    A stride is per update, subject to branches and reloads.
    A modulus describes the update's arithmetic. Outputs are SID register families
    reached by the value. Consumers use the value in a variable step.
    """

    kind: str
    stride: int | None = None
    modulus: int | None = None
    outputs: tuple = ()
    consumers: tuple = ()
    operations: tuple = ()
    reloads: tuple = ()

    @property
    def orbit(self):
        """Distinct residues under repeated strides alone, ignoring branches and reloads."""
        if self.stride is None or not self.modulus:
            return None
        return self.modulus // gcd(self.modulus, self.stride)


def _step(k, modulus):
    """Canonical signed increment in the residue class."""
    half = modulus // 2
    return "step", (k + half) % modulus - half, modulus


def _operations(row, bits):
    """Require a complete summary before inferring a uniform stride."""
    reloads = set(row.get("reloads", ()))
    if (
        row.get("apart")
        or "unknown" in reloads
        or (row.get("loads") and not (reloads or row.get("operations")))
    ):
        return (), ()
    if row.get("sets"):
        reloads.add("constant")
    ops = {_step(k, 1 << bits) for k in row.get("steps", ())}
    ops.update(("toggle", k) for k in row.get("flips", ()))
    ops.update(map(tuple, row.get("operations", ())))
    return tuple(sorted(ops)), tuple(sorted(reloads))


def _kind(row, ops, outputs, consumers, reloads):
    """Identify a form only where the operations or uses establish it."""
    role = row["role"]
    kinds = {op[0] for op in ops}
    if kinds == {"step"} and not row.get("rates"):
        role = "cursor" if row.get("reads") else "counter"
    if role in ("counter", "accumulator", "sweep") and not row.get("reads"):
        if set(outputs) & {"freq", "pw", "cutoff"}:
            return "modulator"
    if role != "latch":
        return role
    if kinds:
        if kinds <= {"clear", "set_bits", "toggle"}:
            return "bit_latch"
        return (
            {"shift": "shift_register", "negate": "sign_flip"}.get(ops[0][0], role)
            if len(kinds) == 1
            else role
        )
    if consumers:
        return "rate_latch"
    if row.get("reads"):
        return "selector"
    if outputs:
        return "register_latch"
    if row.get("after"):
        return "finite_latch"
    return {("stream",): "stream_latch", ("table",): "table_latch", ("copy",): "copy_latch"}.get(
        reloads, role
    )


def recover(moves):
    """Patterns by address for a lift's ``state_moves`` including both halves of a word."""
    rows, consumers = {}, defaultdict(set)
    for group in ("elements", "words", "cells"):
        for a, row in moves.get(group, {}).items():
            rows[int(a)] = group, row
    for a, (_, row) in rows.items():
        if row.get("rates"):
            for source in row.get("by", ()):
                consumers[source].add(a)
    found = {}
    for a, (_, row) in rows.items():
        high = row.get("high")
        ops, reloads = _operations(row, 8 if high is None else 16)
        stride = modulus = None
        if len(ops) == 1 and ops[0][0] == "step" and not row.get("rates"):
            _, stride, modulus = ops[0]
        outputs = tuple(
            sorted(
                {
                    playloop.register(r).removesuffix("_lo").removesuffix("_hi")
                    for r in row.get("regs", ())
                }
            )
        )
        uses = tuple(sorted(consumers[a] | consumers.get(high, set())))
        kind = _kind(row, ops, outputs, uses, reloads)
        found[a] = Pattern(kind, stride, modulus, outputs, uses, ops, reloads)
        if high is not None and high not in rows:
            found[high] = found[a]
    return found

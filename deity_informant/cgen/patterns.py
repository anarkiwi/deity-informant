"""Common update forms of the state recovered by :mod:`playloop`."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import gcd

from . import playloop


@dataclass(frozen=True)
class Pattern:
    """A state update and its uses. Addresses refer to the low byte of a word.

    A stride is per update, subject to the conditions and reloads in the moves.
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


def _update(value, own, bits):
    """The constant operation on the incoming value, including low-bit wrap."""
    if not isinstance(value, dict) or value.get("bits", 8) != bits:
        return None
    op = next((k for k in ("add", "sub", "and", "or", "xor", "shift") if k in value), None)
    if not op or len(value[op]) != 2:
        return None
    x, k = value[op]
    if op == "sub" and x == 0 and k == own:
        return "negate", 0
    if not isinstance(k, int):
        return None
    size = 1 << bits
    if op == "and" and x != own:
        modulus = (k % size) + 1
        inner = _update(x, own, bits)
        if inner and inner[0] == "step" and modulus > 1 and not modulus & (modulus - 1):
            return _step(inner[1], min(inner[2], modulus))
    if op in ("add", "sub"):
        if x != own:
            inner = _update(x, own, bits)
            if not inner or inner[0] != "step" or inner[2] != size:
                return None
            offset = inner[1]
        else:
            offset = 0
        return _step(offset + (k if op == "add" else -k), size)
    if x != own:
        return None
    if op == "and":
        return "clear", ~k % size
    if op == "shift":
        return op, k
    return ("set_bits" if op == "or" else "toggle"), k % size


def _reload(value, own):
    """A direct replacement from a known source, independent of its index calculation."""
    if isinstance(value, int):
        return "constant"
    if not isinstance(value, dict):
        return None
    if "stream" in value:
        return "stream"
    if "element" in value and "at" in value:
        return "table"
    if value.keys() == {"cell"} and "cell" in own and value != own:
        return "copy"
    if "word" in own and value.keys() == {"word"} and len(value["word"]) == 2:
        halves = {_reload(v, x) for v, x in zip(value["word"], own["word"])}
        if len(halves) == 1:
            return halves.pop()
    return None


def _operations(row, own, bits):
    """Separate whole-value updates from reloads, preserving changes of stride."""
    reloads = {"constant"} if row.get("sets") else set()
    if row.get("apart"):
        return (), tuple(reloads)
    ops = {_step(k, 1 << bits) for k in row.get("steps", ())}
    ops.update(("toggle", k) for k in row.get("flips", ()))
    if row.get("loads"):
        loads = [m for m in row.get("moves", ()) if "load" in m]
        if not loads:
            return (), ()
        for m in loads:
            value = m["load"].get("value")
            if "half" in m:
                return (), ()
            if source := _reload(value, own):
                reloads.add(source)
            elif update := _update(value, own, bits):
                if update[:2] == ("step", 0):
                    return (), ()
                ops.add(update)
            else:
                return (), ()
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
    for a, (group, row) in rows.items():
        key = "element" if group == "elements" else "cell"
        high = row.get("high")
        own = {key: a} if high is None else {"word": [{key: a}, {key: high}]}
        ops, reloads = _operations(row, own, 8 if high is None else 16)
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

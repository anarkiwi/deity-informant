"""Choose and check address expressions for individual hardware accesses.

The original call owns the guard, operation and effects. Only its address may
change, and only a checked group selector replaces an SSA address dependency.
"""

from dataclasses import dataclass
from typing import NamedTuple

import numpy as np
from pycparser import c_ast

from ..devices import Named
from . import cnodes as cn, deviceviews, records
from .exprs import E, binary, clean, lit
from .func import Unknown


@dataclass(frozen=True)
class Raw:
    """Retain the original address."""

    reason: str


@dataclass(frozen=True)
class Fixed:
    """One register at a constant machine address."""

    register: Named


class Indexed(NamedTuple):
    """A register selected by sign * selector + bias, within address bounds."""

    selector: str
    sign: int
    bias: int
    register: Named
    lo: int
    hi: int


def fixed(names, address) -> Fixed | Raw:
    """A mirror may name its canonical register but must retain its own address."""
    reg = names(address) if names else None
    if reg is None or reg.addr != address:
        return Raw("no exact register")
    if reg.index is not None and (reg.stride <= 0 or not 0 <= reg.index <= 255):
        return Raw("invalid group member")
    return Fixed(reg)


def verify(f, op, form: Indexed, targets):
    """Check the group claim against the model and the original SSA expression.

    Evaluate at the access under its block guard, including byte arithmetic and
    immutable table lookups. The lift's address set can further restrict that
    domain. A missing selector or target proof is not evidence of equivalence.
    """
    reg = form.register
    if (
        form.sign not in (-1, 1)
        or reg.index is None
        or reg.stride <= 0
        or f.width(form.selector) != 8
    ):
        return False
    if not targets or (min(targets), max(targets)) != (form.lo, form.hi):
        return False
    for address in targets:
        member = f.mod.names(address)
        if (
            member is None
            or member.index is None
            or member.index < 0
            or member != reg._replace(index=member.index)
            or member.addr != address
        ):
            return False
    w = form.selector
    if w == f.kparam:
        domain = f.kvals
    else:
        lo, hi = f.iv_at(w, f.where[id(op)][0].name)
        domain = np.arange(lo, hi + 1, dtype=np.int64)
    try:
        actual = f.evaluate(op.args[0], {w: domain}, {}, True)
    except Unknown:
        return False
    index = form.sign * domain.astype(np.int64) + form.bias
    expected = reg.base + reg.stride * index
    live = np.isin(actual, targets)
    return bool(live.any() and np.all(~live | (actual == expected)))


def choose(f, op) -> Fixed | Indexed | deviceviews.DeviceView | Raw:
    """Prefer verified register indices, then keep the original byte addressing."""
    address, mod = op.args[0], f.mod
    if mod.names is None or f.width(address) != 16:
        return Raw("missing device model or address width")
    base, rest = f.split(address)
    start = fixed(mod.names, base)
    if rest is None:
        form, targets = start, [base]
    else:
        targets = mod.io_set(f, op) or f.addresses(address)
        form = _indexed(f, op, start, rest, targets)
    if isinstance(form, Raw) and getattr(mod, "banks", ()):
        return deviceviews.choose(f, op, targets) or form
    return form


def _indexed(f, op, start, rest, targets):
    if not isinstance(start, Fixed) or start.register.index is None:
        return Raw("not a group base")
    reg = start.register
    if not targets:
        return Raw("unknown targets")
    candidate = records.register_index(f, op, rest, reg.stride)
    if candidate is None:
        return Raw("no affine selector")
    w, sign, bias = candidate
    form = Indexed(w, sign, bias + reg.index, reg, min(targets), max(targets))
    if not verify(f, op, form, targets):
        return Raw("group or address mismatch")
    return form


def matches(node, form: Fixed | Indexed, selector=None):
    """Check the complete address claim, including the index and its orientation."""
    reg = form.register
    if reg.index is None:
        return isinstance(node, c_ast.ID) and node.name == reg.name
    if not (
        isinstance(node, c_ast.FuncCall)
        and isinstance(node.name, c_ast.ID)
        and node.name.name == reg.name
        and node.args is not None
        and len(node.args.exprs) == 1
    ):
        return False
    (arg,) = node.args.exprs
    if isinstance(form, Fixed):
        return cn.key(arg) == cn.key(cn.const(reg.index))
    if form.sign == 1 and not form.bias:
        return cn.key(arg) == cn.key(selector)
    if not isinstance(arg, c_ast.BinaryOp):
        return False
    value, base = (arg.right, arg.left) if form.sign < 0 else (arg.left, arg.right)
    return (
        arg.op == ("+" if form.sign > 0 and form.bias > 0 else "-")
        and cn.key(value) == cn.key(selector)
        and cn.key(base) == cn.key(cn.const(abs(form.bias)))
    )


def emit(form: Fixed | Indexed | Raw, names, expression) -> E | None:
    """Print a checked address, or return None for the caller's ordinary address."""
    if isinstance(form, Raw):
        return None
    reg = form.register
    selector = None
    if isinstance(form, Indexed):
        by = clean(expression(form.selector), 8)
        selector = by.node
        if form.sign < 0:
            by = binary("-", lit(form.bias, 16), by, 16)
        elif form.bias:
            by = binary("+" if form.bias > 0 else "-", by, lit(abs(form.bias), 16), 16)
        index, lo, hi, refs = by.node, form.lo, form.hi, by.refs
    else:
        index = None if reg.index is None else lit(reg.index, 8).node
        lo = hi = reg.addr
        refs = frozenset()
    node = cn.ident(reg.name) if index is None else cn.call(reg.name, index)
    if not matches(node, form, selector):
        raise ValueError("device address disagrees with plan")
    previous = names.setdefault(reg.name, reg)
    if (previous.index is None) != (reg.index is None) or previous._replace(index=reg.index) != reg:
        raise ValueError(f"inconsistent definition of {reg.name}")
    if reg.index is not None and hi > previous.addr:
        names[reg.name] = reg._replace(index=(hi - reg.base) // reg.stride)
    return E(node, lo, hi, True, refs=refs)

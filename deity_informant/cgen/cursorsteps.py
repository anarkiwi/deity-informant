"""Recover cursor reads and advances within straight-line statement sequences."""

from itertools import count

from pycparser import c_ast as c
from wayward_eagle.c import query as cq

from . import cnodes as cn, lookaside, wordviews


def _id(node):
    return node.name if isinstance(node, c.ID) else None


def _add(expr, value, delta=1):
    return cn.key(expr) == cn.key(cn.binop("+", value, cn.const(delta)))


def _call(node, name):
    return isinstance(node, c.FuncCall) and _id(node.name) == name


def _pair(word):
    """Low and high byte of a word assembled from simple identifiers."""
    if _call(word, wordviews.JOIN) and all(_id(x) for x in word.args.exprs):
        return tuple(word.args.exprs)
    if isinstance(word, c.BinaryOp) and word.op == "|":
        for up, low in ((word.left, word.right), (word.right, word.left)):
            high = lookaside.shifted(up, "<<")
            if cn.cast_type(high) == "uint16_t" and _id(high.expr) and _id(low):
                return low, high.expr
    return None


def _carry_trap(st, old):
    if not isinstance(st, c.If) or st.iffalse or not isinstance(st.iftrue, c.Compound):
        return False
    branch = st.iftrue.block_items or ()
    return (
        len(branch) == 1
        and _call(branch[0], "trap")
        and cn.key(st.cond) == cn.key(cn.binop("==", old, cn.const(255)))
    )


def _stored_pair(word, stores, aliases):
    """Match the two destination cells to a contiguous word read."""
    if not _call(word, lookaside.NEXT):
        return None
    base, index = word.args.exprs
    span = aliases.get(_id(base))
    if not span or cn.key(index) != cn.key(cn.const(0)):
        return None
    names = [cn.definition(st)[0] for st in stores]
    for offset, name in enumerate(names):
        cell = aliases.get(name)
        if (
            not cell
            or cell["indexed"]
            or cell["region"] != span["region"]
            or cell["offset"] != span["offset"] + offset
        ):
            return None
    return tuple(map(cn.ident, names))


def _pointer(items, i, read, fresh, aliases):
    """Step a local word and keep both state writes or the original carry trap."""
    if i == 0 or not isinstance(items[i - 1], c.Decl):
        return None
    j = i + 1
    if j < len(items) and _call(items[j], "io_write"):
        if any(not isinstance(x, (c.ID, c.Constant)) for x in items[j].args.exprs):
            return None
        j += 1
    if j + 1 >= len(items) or not isinstance(items[j], c.Assignment):
        return None
    before = items[i - 1]
    addr = read.args.exprs[1]
    split = _pair(addr)
    if split and cn.is_byte(before.type):
        low, high = split
        dest = _id(before.init)
        if not dest or _id(low) != before.name:
            return None
    elif (
        _id(addr) == before.name
        and cq.spelled(before.type, "uint16_t")
        and (parts := _pair(before.init) or _stored_pair(before.init, items[j : j + 2], aliases))
    ):
        low, high = parts
        dest = low.name
    else:
        return None
    target, step = cn.definition(items[j])
    old = low if split else addr
    if target != dest or not _add(step, old) or dest == high.name:
        return None
    carry = items[j + 1]
    if split:
        if not _carry_trap(carry, old):
            return None
    else:
        upper, value = cn.definition(carry)
        if upper != high.name or not isinstance(carry, c.Assignment):
            return None
        shifted = lookaside.shifted(value, ">>")
        if cn.cast_type(shifted) != "uint16_t" or not _add(shifted.expr, old):
            return None
    cursor = fresh()
    # Keep the increment at the write when a call separates a low-byte step from the read.
    delayed = split and j != i + 1
    read.args.exprs[1] = cn.ident(cursor) if delayed else c.UnaryOp("p++", cn.ident(cursor))
    advanced = c.UnaryOp("++", cn.ident(cursor)) if delayed else cn.ident(cursor)
    items[j].rvalue = cn.cast("uint8_t", advanced)
    if not split:
        carry.rvalue = cn.binop(">>", cn.ident(cursor), cn.const(8))
    items.insert(i, cn.decl(cursor, "uint16_t", addr))
    return "carry_trap" if split else "carry"


def _advance(read, step):
    """Move an immediate position update into a single, unconditional read."""
    args = read.args.exprs
    pos = args[-1]
    if not _id(pos) or any(not _id(x) or x.name == pos.name for x in args[:-1]):
        return False
    if isinstance(step, c.UnaryOp) and step.op == "++" and _id(step.expr) == pos.name:
        args[-1] = c.UnaryOp("p++", step.expr, coord=step.coord)
        return True
    if (
        isinstance(step, c.Assignment)
        and cn.definition(step)[0] == pos.name
        and _add(step.rvalue, pos)
    ):
        args[-1] = c.UnaryOp("p++", pos, coord=step.coord)
        return True
    return False


def recover(fn, sequence, aliases=None):
    """Report decisions for standalone reads, without crossing branches or moving stores."""
    taken = {x.name for x in cn.walk(fn) if isinstance(x, (c.ID, c.Decl))}
    names = (s for i in count() if (s := f"cursor{i}") not in taken)

    def fresh():
        return next(names)

    rows = []
    for block in list(cq.walk(fn.body)):
        if not isinstance(block, c.Compound):
            continue
        items = block.block_items or []
        for i in range(len(items) - 1, -1, -1):
            st = items[i]
            if not isinstance(st, c.Decl) or not cn.is_byte(st.type):
                continue
            read = st.init
            data = _call(read, lookaside.DATA)
            if not data and not _call(read, sequence):
                continue
            row = {"function": fn.decl.name, "table": _id(read.args.exprs[0]), "recovered": False}
            rows.append(row)
            if i + 1 < len(items) and _advance(read, items[i + 1]):
                del items[i + 1]
                row.update(recovered=True, kind="advance")
            elif data and (kind := _pointer(items, i, read, fresh, aliases or {})):
                row.update(recovered=True, kind=kind)
            else:
                row["reason"] = "no_proven_step"
    return rows

"""An element stepped in place, as one update of it (docs/cgen.md, *Updates in the C*).

A place that is given what it holds and more is ``p += x``, or ``++p`` and ``--p`` for one. A
variable given the value a place is then stepped to is the update's own, ``s = --p``, and where
a condition reads it first and nothing does after, the condition holds a step by one.
"""

from __future__ import annotations

import copy
from dataclasses import replace

from pycparser import c_ast
from wayward_eagle.c import query as cq

from . import cnodes as cn

BLOCKS = {c_ast.Compound: "block_items", c_ast.Case: "stmts", c_ast.Default: "stmts"}
EFFECTS = (c_ast.FuncCall, c_ast.Assignment)


def _site(p):
    """The identifier recording the access of place ``p``: a variable, an element whose index
    calls and writes nothing or a field of such a row; else None."""
    if isinstance(p, c_ast.ID):
        return p
    if isinstance(p, c_ast.ArrayRef) and isinstance(p.name, c_ast.ID):
        return None if any(isinstance(x, EFFECTS) for x in cq.walk(p.subscript)) else p.name
    if isinstance(p, c_ast.StructRef) and isinstance(p.name, c_ast.FuncCall):
        inner = (x for a in p.name.args.exprs for x in cq.walk(a))
        return None if any(isinstance(x, EFFECTS) for x in inner) else p.name.coord.halves[0]
    return None


def _uses(name, nodes):
    """How often ``nodes`` name variable ``name``."""
    return sum(isinstance(x, c_ast.ID) and x.name == name for n in nodes for x in cq.walk(n))


def _step(x, p):
    """``(op, by)`` where ``x`` is place ``p`` stepped, or None."""
    if not isinstance(x, c_ast.BinaryOp) or x.op not in ("+", "-"):
        return None
    ways = [(x.left, x.right), (x.right, x.left)][: 1 + (x.op == "+")]
    return next(((x.op, by, at) for at, by in ways if cn.key(at) == cn.key(p)), None)


def _update(p, step):
    """Place ``p`` stepped by ``step`` (:func:`_step`), its access that of the read too."""
    op, by, read = step
    p = copy.deepcopy(p)
    at, was = _site(p), _site(read)
    if isinstance(at.coord, cn.Prov) and isinstance(was.coord, cn.Prov):
        prior = (was.coord.origin,) if was.coord.origin is not None else ()
        at.coord = replace(
            at.coord,
            also=(was.coord.access, *was.coord.also),
            companions=prior + was.coord.companions,
        )
    if cn.key(by) == cn.key(cn.const(1)):
        return c_ast.UnaryOp(op * 2, p)
    return c_ast.Assignment(op + "=", p, by)


def _first(cond, name, own):
    """Whether ``cond`` evaluates variable ``name`` first, once, and beside nothing but the
    variables ``own`` of its function: what may read the place is then ordered after it."""
    if _uses(name, [cond]) != 1:
        return False
    while isinstance(cond, c_ast.BinaryOp) and cond.op in ("&&", "||"):
        cond = cond.left
    inner = list(cq.walk(cond))
    apart = not any(isinstance(x, (*EFFECTS, c_ast.ArrayRef, c_ast.StructRef)) for x in inner)
    ids = {x.name for x in inner if isinstance(x, c_ast.ID)}
    return apart and name in ids and ids <= own


class Updates:
    """The updates in a function whose variables are ``own`` and byte variables, the state's
    among them, ``bytes_``; none of the arrays ``apart``."""

    def __init__(self, apart, bytes_, own):
        self.apart, self.bytes, self.own = apart, bytes_, own

    def place(self, p):
        """Whether ``p`` is a place (:func:`_site`) to update: memory, not a variable of the
        function, a value whose step is an assignment."""
        at = _site(p)
        return at is not None and at.name not in self.apart and at.name not in self.own

    def given(self, st):
        """``(variable, value)`` a statement gives a byte variable, or None."""
        if isinstance(st, c_ast.Decl) and st.name in self.bytes and st.init is not None:
            return st.name, st.init
        if isinstance(st, c_ast.Assignment) and st.op == "=" and isinstance(st.lvalue, c_ast.ID):
            return (st.lvalue.name, st.rvalue) if st.lvalue.name in self.bytes else None
        return None

    def items(self, items):
        """Statements ``items`` with each step of a place one update."""
        out = []
        for st in items:
            if (got := self.joined(out[-1], st) if out else None) is not None:
                out[-1] = got
            else:
                out.append(self.single(st))
        for i in range(len(out) - 2, -1, -1):
            if self.tested(out[i], out[i + 1], out[i + 2 :]):
                del out[i]
        return out

    def single(self, st):
        """Statement ``st``, or the update it is."""
        if isinstance(st, c_ast.Assignment) and st.op == "=" and self.place(st.lvalue):
            if step := _step(st.rvalue, st.lvalue):
                return _update(st.lvalue, step)
        return st

    def joined(self, before, st):
        """``before``, giving a byte variable the value ``st`` stores where it was read from, as
        one statement with it, or None."""
        if not isinstance(st, c_ast.Assignment) or st.op != "=" or not self.place(st.lvalue):
            return None
        got = self.given(before)
        if got is None or got[0] not in self.own or _uses(got[0], [st.lvalue]):
            return None
        if isinstance(st.lvalue, c_ast.ID) and st.lvalue.name not in self.bytes:
            return None
        step = _step(got[1], st.lvalue)
        if step is None or cn.key(st.rvalue) != cn.key(cn.ident(got[0])):
            return None
        out = copy.copy(before)
        setattr(out, "init" if isinstance(out, c_ast.Decl) else "rvalue", _update(st.lvalue, step))
        return out

    def tested(self, before, st, after):
        """Whether ``st`` is an ``if`` now holding the step by one declaration ``before`` gives a
        variable only its condition reads: the test of a counter."""
        if not isinstance(before, c_ast.Decl) or not isinstance(st, c_ast.If):
            return False
        step, name = before.init, before.name
        if (
            not isinstance(step, c_ast.UnaryOp)
            or step.op not in ("++", "--")
            or _uses(name, [st, *after]) != 1
            or not _first(st.cond, name, self.own)
        ):
            return False
        whole = cn.key(cn.ident(name))
        st.cond = cq.replaced(st.cond, lambda x: step if cn.key(x) == whole else None)
        return True


def settle(nodes, apart=frozenset(), state=()):
    """Make each step of a place in ``nodes`` one update, but of the arrays ``apart``;
    ``state`` the declarations of the state's variables."""
    held = {n.name for n in [*nodes, *state] if isinstance(n, c_ast.Decl) and cn.is_byte(n.type)}
    for fn in (n for n in nodes if isinstance(n, c_ast.FuncDef)):
        decls = [x for x in cn.walk(fn) if isinstance(x, c_ast.Decl)]
        bytes_ = held | {x.name for x in decls if cn.is_byte(x.type)}
        updates = Updates(apart, bytes_, {x.name for x in decls})
        for b in [b for b in cn.walk(fn.body) if type(b) in BLOCKS]:
            attr = BLOCKS[type(b)]
            setattr(b, attr, updates.items(getattr(b, attr) or []))

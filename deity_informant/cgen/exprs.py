"""C expressions with their exact integer range under C's promotions: a truncating cast is
printed only where a wider value would change a comparison, shift or subscript, and an operand
is made unsigned only where 16-bit ``int`` arithmetic could overflow.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from cloudchaymber.isa import OPCODES as OPS
from pycparser import c_ast
from wayward_eagle.c import stmt as cs

from . import cnodes as cn

CTYPE = {1: "uint8_t", 8: "uint8_t", 16: "uint16_t"}


CMP = {0: "==", 1: "!=", 2: "<", 3: "<=", 4: ">", 5: ">=", 6: "<", 7: "<=", 8: ">", 9: ">="}


FLIP = cs.COMPARISONS


BINOP = {
    "arith.addi": "+",
    "arith.subi": "-",
    "arith.muli": "*",
    "arith.divui": "/",
    "arith.remui": "%",
    "arith.andi": "&",
    "arith.ori": "|",
    "arith.xori": "^",
    "arith.shli": "<<",
    "arith.shrui": ">>",
}


#: Operations on signed operands, printed on ``intN_t`` casts.
SIGNED = {"arith.shrsi": ">>", "arith.divsi": "/", "arith.remsi": "%"}


#: ``min``/``max``: the predicate under which each picks its first operand.
MINMAX = {"arith.maxui": 8, "arith.minui": 6, "arith.maxsi": 4, "arith.minsi": 2}


INT16 = (-0x8000, 0x7FFF)


@dataclass(frozen=True)
class E:  # pylint: disable=too-many-instance-attributes
    """A C expression: its ``c_ast`` node, exact range, whether it is unsigned where ``int``
    has 16 bits, whether it reads memory, the variables it reads and its operands
    ``(operator, left, right)`` when it is a comparison or negation."""

    node: c_ast.Node
    lo: int = 0
    hi: int = 0
    uns: bool = False
    mem: bool = False
    refs: frozenset = field(default_factory=frozenset)
    parts: tuple | None = None

    @property
    def op(self):
        """The top operator: a binary or unary operator, ``"cast"``, ``"?:"`` or none."""
        n = self.node
        if isinstance(n, (c_ast.BinaryOp, c_ast.UnaryOp)):
            return n.op
        return (
            "cast" if isinstance(n, c_ast.Cast) else "?:" if isinstance(n, c_ast.TernaryOp) else ""
        )


def lit(v, width):
    """A literal of ``width`` bits: decimal below 10, else hex, unsigned near ``INT16_MAX``."""
    v &= (1 << width) - 1
    return E(cn.const(v, 0x7F00 <= v <= 0x7FFF), lo=v, hi=v, uns=v > 0x7EFF)


def is_lit(e, v=None):
    """Whether ``e`` is an integer literal (of value ``v``)."""
    return isinstance(e.node, c_ast.Constant) and (v is None or e.lo == e.hi == v)


def var(name, width):
    """A variable of ``width`` bits."""
    return E(cn.ident(name), lo=0, hi=(1 << width) - 1, uns=width == 16, refs=frozenset([name]))


def named(name, lo=0, hi=255, uns=False, mem=False, refs=frozenset()):
    """The expression named ``name`` (a macro, enumerator, array element or register)."""
    return E(cn.ident(name), lo, hi, uns, mem, refs)


def join(*es):
    """The ``mem`` and ``refs`` of expressions ``es`` combined."""
    return {"mem": any(e.mem for e in es), "refs": frozenset().union(*(e.refs for e in es))}


def plus(*es):
    """The 16-bit sum of expressions ``es``, left to right."""
    out = es[0]
    for e in es[1:]:
        out = binary("+", out, e, 16)
    return out


def cast(e, ctype, width, signed=False):
    """``e`` converted to ``ctype``: a conversion to an integer type at least as wide that
    it applies first is subsumed, as the outer one reduces modulo its width."""
    half = 1 << (width - 1)
    lo, hi = (-half, half - 1) if signed else (0, (1 << width) - 1)
    inner = e.node
    while (t := cn.cast_type(inner)) is not None and cn.BITS[t] >= width:
        inner = inner.expr
    return E(cn.cast(ctype, inner), lo, hi, width == 16 and not signed, **join(e))


def clean(e, width):
    """``e`` reduced to ``width`` bits, by a cast (a mask below a byte) when its range exceeds
    them."""
    if 0 <= e.lo and e.hi < (1 << width):
        return e
    if width < 8:
        return binary("&", e, lit((1 << width) - 1, width), 8)
    return cast(e, CTYPE[width], width)


def stored(e, width):
    """``e`` as the value of an assignment to a ``width``-bit unsigned object, which reduces
    it modulo its width: an outer integer cast at least as wide is subsumed, but on a
    constant, whose truncation it states."""
    t = cn.cast_type(e.node)
    if t is not None and t[0] == "u" and cn.BITS[t] >= max(width, 8) and (e.refs or e.mem):
        return replace(e, node=e.node.expr)
    return e


def _range(sym, a, b):
    if sym == "<<":
        return a.lo << b.lo, a.hi << b.hi
    if sym == ">>":
        return a.lo >> b.hi, a.hi >> b.lo
    if sym == "+":
        return a.lo + b.lo, a.hi + b.hi
    if sym == "-":
        return a.lo - b.hi, a.hi - b.lo
    if sym == "*":
        ps = [x * y for x in (a.lo, a.hi) for y in (b.lo, b.hi)]
        return min(ps), max(ps)
    if sym == "&":
        return 0, min(a.hi, b.hi)
    if sym == "%":
        return 0, max(0, min(a.hi, b.hi - 1))
    top = min((1 << max(a.hi, b.hi).bit_length()) - 1, a.hi + b.hi)
    return (max(a.lo, b.lo) if sym == "|" else 0), top


def binary(sym, a, b, width):
    """``a sym b`` with its exact range; an operand becomes unsigned where the result would
    overflow a 16-bit ``int``."""
    if sym in (">>", "/", "%") or (sym in ("&", "|", "^") and min(a.lo, b.lo) < 0):
        a, b = clean(a, width), clean(b, width)
    rng = _range(sym, a, b)
    uns = a.uns or (b.uns and sym not in ("<<", ">>"))
    if not uns and (rng[0] < INT16[0] or rng[1] > INT16[1]):
        if is_lit(a):
            a = replace(a, node=cn.const(a.lo, True), uns=True)
        else:
            a = cast(a, "uint16_t", 16)
        uns = True
    node = cn.binop(sym, a.node, b.node)
    if sym == "|" and width == 16:
        for up, low in ((a, b), (b, a)):
            if not (0 <= up.lo <= up.hi <= 65535 and 0 <= low.lo <= low.hi <= 255):
                continue
            if is_lit(up) and up.lo and up.lo % 256 == 0:
                cn.prov(node).word_kind = "page"
            elif (
                isinstance(up.node, c_ast.BinaryOp)
                and up.node.op == "<<"
                and cn.key(up.node.right) == cn.key(cn.const(8))
            ):
                cn.prov(node).word_kind = "computed"
    return E(node, rng[0], rng[1], uns, **join(a, b))


def compare(sym, a, b):
    """``a sym b``."""
    return E(cn.binop(sym, a.node, b.node), 0, 1, parts=(sym, a, b), **join(a, b))


def negated(e):
    """The logical negation of truth value ``e``."""
    if e.lo == e.hi and not e.mem and not e.refs:
        return lit(int(not e.lo), 1)
    if e.parts and e.parts[0] in FLIP:
        return compare(FLIP[e.parts[0]], e.parts[1], e.parts[2])
    if e.parts and e.parts[0] == "!":
        return e.parts[1]
    return E(c_ast.UnaryOp("!", e.node), 0, 1, parts=("!", e), **join(e))


def truth(e):
    """``e`` as a condition: ``x != 0`` as ``x``, ``x == 0`` as ``!x``."""
    if e.parts and e.parts[0] in ("==", "!=") and is_lit(e.parts[2], 0) and e.parts[1].lo >= 0:
        x = e.parts[1]
        x = truth(x) if x.hi == 1 else x
        return x if e.parts[0] == "!=" else negated(x)
    return e


def scaled(c, a, b):
    """``c ? a : b`` with one arm zero and the other a literal ``k`` as a product, ``c * k``
    (``!c * k``), which decides nothing; else None."""
    for t, k, z in ((c, a, b), (negated(c), b, a)):
        if is_lit(z, 0) and is_lit(k) and 0 <= t.lo <= t.hi <= 1:
            return t if k.lo == 1 else binary("*", t, k, 16)
    return None


def ternary(c, a, b, **kw):
    """``c ? a : b``."""
    rng = {"lo": min(a.lo, b.lo), "hi": max(a.hi, b.hi), "uns": a.uns or b.uns}
    rng.update(kw)
    return E(c_ast.TernaryOp(c.node, a.node, b.node), **rng, **join(c, a, b))


def twos(v, width):
    """``v`` of ``width`` bits read as two's complement."""
    half = 1 << (width - 1)
    return (v ^ half) - half


def enum_lit(names, v):
    """Enumerator ``names[v]`` as a constant expression."""
    return named(names[int(v)], int(v), int(v))


def logic(sym, es):
    """``es`` joined by ``&&`` or ``||`` (none: the operator's identity)."""
    if not es:
        return lit(int(sym == "&&"), 1)
    if len(es) == 1:
        return es[0]
    node = es[0].node
    for e in es[1:]:
        node = cn.binop(sym, node, e.node)
    return E(node, 0, 1, **join(*es))


def enum_names(cell, vals):
    """``{value: name}`` of an opcode cell named ``cell`` holding ``vals``: each value by the
    mnemonic of the instruction it makes, with its mode where the mnemonic repeats and its
    value where both do."""
    ops = [OPS[v] for v in vals]

    def name(v, mn, mode):
        if sum(m == mn for m, _ in ops) == 1:
            return mn
        return (
            f"{mn}_{mode.upper()}" if ops.count((mn, mode)) == 1 else f"{mn}_{mode.upper()}_{v:02X}"
        )

    return {v: f"{cell}_{name(v, *op)}" for v, op in zip(vals, ops)}

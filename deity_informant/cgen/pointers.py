"""Words the C joins of two adjacent bytes of a region, for the compact form's ``CGEN_WORD``."""

from pycparser import c_ast as c
from wayward_eagle.c import query as q
from wayward_eagle.c.ints import literal

from . import cnodes as cn


def _literal(node):
    """Integer value of a literal index or offset, or None for other expressions."""
    if isinstance(node, c.Constant) and (got := literal(node, 16)) is not None:
        return got[0]
    return None


def _word(pair):
    region, start = pair
    low = cn.index(region, cn.const(start))
    high = cn.binop("<<", cn.cast("uint16_t", cn.index(region, cn.const(start + 1))), cn.const(8))
    return cn.binop("|", low, high)


def region_words(nodes, sizes):
    """The ``(region, i)`` each little-endian read of two adjacent bytes in ``nodes`` starts at."""
    pairs = set()
    for node in nodes:
        for expr in q.walk(node):
            if not _operation(expr, "|"):
                continue
            for low in (expr.left, expr.right):
                if not isinstance(low, c.ArrayRef) or not isinstance(low.name, c.ID):
                    continue
                name, start = low.name.name, _literal(low.subscript)
                if start is None or not 0 <= start < sizes.get(name, 0) - 1:
                    continue
                pair = (name, start)
                if pair not in pairs and cn.key(expr) in words([pair]):
                    pairs.add(pair)
    return pairs


def words(pairs):
    """``{key: pair}`` of the join of each of ``pairs``, its operands in either order."""
    result = {}
    for pair in pairs:
        word = _word(pair)
        result[cn.key(word)] = pair
        result[cn.key(cn.binop("|", word.right, word.left))] = pair
    return result


def _operation(expr, op):
    return isinstance(expr, c.BinaryOp) and expr.op == op

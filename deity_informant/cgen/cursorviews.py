"""Recognize sentinel-controlled positions from the typed address and selection."""

from dataclasses import replace

from pycparser import c_ast as c
from wayward_eagle.c import query
from wayward_eagle.c.ints import literal

from . import cnodes as cn, lookaside

NEXT = "cursor_next"
MACROS = {
    NEXT: "#define cursor_next(o, base, pos, sentinel, reset) \\\n"
    "  ((o)[(uint16_t)(((base) + (pos)) - o##_ORG)] == (sentinel) ? (reset) : (pos))"
}


def spelled(table, base, candidate, sentinel, reset):
    """Expand a cursor step for the bytewise reader."""
    at = lookaside.spelled(lookaside.DATA, table, None, f"({base}) + ({candidate})")
    return f"({at} == ({sentinel}) ? ({reset}) : ({candidate}))"


def _read(node):
    return isinstance(node, c.FuncCall) and getattr(node.name, "name", None) == lookaside.DATA


def _choice(node):
    """Return the probe, sentinel, reset and continuation in equality order."""
    test, yes, no = node.cond, node.iftrue, node.iffalse
    if isinstance(test, c.UnaryOp) and test.op == "!":
        test, yes, no = test.expr, no, yes
    if _read(test):
        return test, cn.const(0), no, yes
    if isinstance(test, c.BinaryOp) and test.op in ("==", "!="):
        if test.op == "!=":
            yes, no = no, yes
        for probe, value in ((test.left, test.right), (test.right, test.left)):
            if _read(probe):
                return probe, value, yes, no
    probe = next((x for x in cn.walk(test) if _read(x)), None)
    return probe, None, None, None


def _integer(node):
    if isinstance(node, c.Constant) and (pair := literal(node, 16)):
        return pair[0]
    return None


def _cursor(node):
    """Accept the same identifier, optionally stepped or converted, on both paths."""
    while cn.cast_type(node):
        node = node.expr
    if isinstance(node, c.BinaryOp) and node.op in ("+", "-") and _integer(node.right) is not None:
        node = node.left
    return node.name if isinstance(node, c.ID) else None


def _step(node, function, rows):
    probe, sentinel, reset, candidate = _choice(node)
    if probe is None:
        return None
    table, address = probe.args.exprs
    halves = probe.coord.halves if isinstance(probe.coord, cn.Prov) else ()
    source = (halves or (table,))[0].coord
    pcs = ()
    if isinstance(source, cn.Prov):
        pcs = source.origin.pcs if source.origin else source.access[0]
    row = {
        "function": function,
        "pcs": [int(pc) for pc in pcs if pc is not None],
        "table": table.name if isinstance(table, c.ID) else None,
        "sentinel": _integer(sentinel),
        "cursor": _cursor(candidate),
        "candidate": cn.key(candidate),
        "reset": _integer(reset) if isinstance(reset, c.Constant) else cn.key(reset),
        "recovered": False,
    }
    rows.append(row)
    if sentinel is None:
        row["reason"] = "predicate"
        return None
    if not isinstance(table, c.ID) or not isinstance(address, c.BinaryOp) or address.op != "+":
        row["reason"] = "address"
        return None
    base, pos = address.left, address.right
    if cn.key(base) == row["candidate"]:
        base, pos = pos, base
    row["base"] = base.name if isinstance(base, c.ID) else cn.key(base)
    if row["sentinel"] is None or row["sentinel"] > 255:
        row["reason"] = "sentinel"
    elif cn.key(pos) != row["candidate"]:
        row["reason"] = "different_position"
    elif row["cursor"] is None:
        row["reason"] = "unstable_position"
    elif isinstance(base, c.ExprList) or isinstance(reset, c.ExprList):
        row["reason"] = "comma_expression"
    else:
        row["recovered"] = True
        call = cn.call(NEXT, table, base, pos, sentinel, reset)
        at = node.coord if isinstance(node.coord, cn.Prov) else cn.Prov("", 0)
        call.coord = replace(at, halves=halves or (table,))
        return call
    return None


def recover(nodes):
    """Replace each supported cursor selection and retain evidence for every probe."""
    rows = []

    def rewrite(node):
        if isinstance(node, c.TernaryOp) and (call := _step(node, function, rows)):
            call.args = query.replaced(call.args, rewrite)
            return call
        return None

    out = []
    for node in nodes:
        function = node.decl.name if isinstance(node, c.FuncDef) else None
        out.append(query.replaced(node, rewrite) if function else node)
    return out, rows

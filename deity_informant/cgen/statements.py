"""Rewrites of printed C statements that need no fact of the program: shared tails and jumps,
choices, initializers, the names of pieces, and functions alike but for their names."""

from __future__ import annotations

import copy
from collections import Counter

from pycparser import c_ast
from wayward_eagle.c import is_helper, query as cq, stmt as cs

from . import cnodes as cn, exits


def namer(hw):
    """A namer of the pieces ``reduce_function`` cuts a function into: the function's name
    and the piece's role (:func:`_role`; ``hw`` the register names), numbered from the second
    piece of a role on."""
    seen = Counter()

    def name(parent, fd):
        base = f"{parent}_{_role(fd, hw)}"
        seen[base] += 1
        return base if seen[base] == 1 else f"{base}_{seen[base]}"

    return name


def _role(fd, hw):
    """What piece ``fd`` does: writes or reads its first register of ``hw`` by name, else
    I/O, else loops, else returns an exit code (``step``), a value, or nothing (``update``)."""
    nodes = list(cn.walk(fd.body))
    calls = [n.name for n in nodes if isinstance(n, c_ast.FuncCall)]
    callees = {c.name for c in calls if isinstance(c, c_ast.ID)}
    regs = sorted({n.name for n in nodes if isinstance(n, c_ast.ID)} & set(hw))
    verb = "write" if "io_write" in callees else "read"
    if regs:
        return f"{verb}_{regs[0].lower()}"
    if callees & {"io_write", "io_read"}:
        return f"{verb}_io"
    if any(isinstance(n, (c_ast.For, c_ast.While, c_ast.DoWhile)) for n in nodes):
        return "loop"
    t = fd.decl.type.type
    if isinstance(t, c_ast.TypeDecl) and getattr(t.type, "names", None) == ["void"]:
        return "update"
    rets = [n.expr for n in nodes if isinstance(n, c_ast.Return) and n.expr is not None]
    return "step" if all(isinstance(r, c_ast.Constant) for r in rets) else "value"


#: The jumps a statement list may end with.
JUMPS = (c_ast.Return, c_ast.Break, c_ast.Continue, c_ast.Goto, c_ast.AttributedStatement)


#: The functions that never return.
NORETURN = frozenset({"trap"})


def iff(cond, then, els, neg):
    """``if (cond) { then } else { els }``, ``neg`` its condition negated."""
    st = cs.iff(cond, then, els)
    cn.prov(st).neg = neg
    return st


def negation(st):
    """The negation of ``if`` statement ``st``'s condition."""
    neg = st.coord.neg if isinstance(st.coord, cn.Prov) else None
    return neg if neg is not None else cs.negate(st.cond)


def expressions(items):
    """Statements ``items`` (assignments and calls, and a guarded store: an ``if`` of one
    without ``else``, as ``cond ? store : 0``) as the expressions of a comma list."""
    out = []
    for st in items:
        if isinstance(st, c_ast.If) and st.iffalse is None:
            body = st.iftrue.block_items if isinstance(st.iftrue, c_ast.Compound) else [st.iftrue]
            inner = expressions(body or [])
            assert len(inner) == 1, st
            st = c_ast.TernaryOp(st.cond, inner[0], c_ast.Constant("int", "0"))
        assert isinstance(st, (c_ast.Assignment, c_ast.FuncCall, c_ast.TernaryOp)), st
        out.append(st)
    return out


def _carried(st, expr):
    """Carry a folded statement's marker on its conditionally evaluated expression."""
    rec = cn.rec_of(st)
    return expr if rec is None else cn.marked(expr, rec)


def _choice(st, types):
    """Fold a choice of integer values stored to one unsigned byte or word."""
    left, right = cs.block(st.iftrue), cs.block(st.iffalse)
    if len(left) != 1 or len(right) != 1:
        return st
    a, b = left[0], right[0]
    if not all(
        isinstance(x, c_ast.Assignment) and x.op == "=" and isinstance(x.lvalue, c_ast.ID)
        for x in (a, b)
    ):
        return st
    dest = types.get(a.lvalue.name)
    if not (
        a.lvalue.name == b.lvalue.name
        and isinstance(dest, c_ast.TypeDecl)
        and isinstance(dest.type, c_ast.IdentifierType)
        and dest.type.names in (["uint8_t"], ["uint16_t"])
    ):
        return st
    value = c_ast.TernaryOp(st.cond, _carried(a, a.rvalue), _carried(b, b.rvalue))
    return c_ast.Assignment("=", a.lvalue, value, st.coord)


def conditionals(fd, outer):
    """Fold same-destination choices in reduced integer C."""
    types = dict(outer)
    types.update((n.name, n.type) for n in cq.walk(fd) if isinstance(n, c_ast.Decl))
    for body, i, st in cs.positions(fd.body.block_items):
        exits.readable(st, types)
        if isinstance(st, c_ast.If) and cs.block(st.iffalse):
            body[i] = _choice(st, types)


def _tail_sites(items):
    """Yield early exits whose fallthrough suffix leads directly to the common call."""
    for i, branch in enumerate(items):
        if not isinstance(branch, c_ast.If):
            continue
        yes = cs.block(branch.iftrue)
        if branch.iffalse is None and len(yes) >= 2 and isinstance(yes[-1], c_ast.Return):
            if yes[-1].expr is None and isinstance(yes[-2], c_ast.FuncCall):
                yield items, i, yes
        if i == len(items) - 1:
            yield from _tail_sites(yes)
            yield from _tail_sites(cs.block(branch.iffalse))


def _tail_argument(early, common):
    """One constant operation on an existing argument can share the call setup."""
    if not early.args or cn.key(early.name) != cn.key(common.name):
        return None
    if len(early.args.exprs) != len(common.args.exprs):
        return None
    pairs = list(zip(early.args.exprs, common.args.exprs))
    changed = [i for i, (a, b) in enumerate(pairs) if cn.key(a) != cn.key(b)]
    if len(changed) == 1:
        index = changed[0]
        expr, base = pairs[index]
        if (
            isinstance(expr, c_ast.BinaryOp)
            and expr.op in {"&", "|", "^", "+", "-"}
            and isinstance(expr.right, c_ast.Constant)
            and cn.key(expr.left) == cn.key(base)
        ):
            return index
    return None


def join_tail_calls(fd, pieces):
    """Keep one call to an outlined piece when a branch only adjusts one argument."""
    body = fd.body.block_items
    if not body or len(body) < 2 or not isinstance(body[-2], c_ast.If):
        return
    common = body[-1]
    if not (
        isinstance(common, c_ast.FuncCall)
        and isinstance(common.name, c_ast.ID)
        and common.name.name in pieces
        and common.args
    ):
        return
    for items, i, yes in _tail_sites(body[-2:-1]):
        early = yes[-2]
        index = _tail_argument(early, common)
        if index is None:
            continue
        flag = "alternate"
        names = {n.name for n in cn.walk(common) if isinstance(n, c_ast.ID)}
        if any(
            isinstance(n, (c_ast.Label, c_ast.Case, c_ast.Default))
            or isinstance(n, c_ast.Decl)
            and n.name in names
            for n in cn.walk(body[-2])
        ):
            return
        if any(isinstance(n, (c_ast.Decl, c_ast.ID)) and n.name == flag for n in cn.walk(fd)):
            return
        branch = items[i]
        branch.iftrue = c_ast.Compound([*yes[:-2], cn.assign(flag, cn.const(1))])
        if items[i + 1 :]:
            branch.iffalse = c_ast.Compound(items[i + 1 :])
            del items[i + 1 :]
        args = common.args.exprs
        for j, arg in enumerate(args):
            if j != index:
                cn.agree([arg], [early.args.exprs[j]])
        args[index] = c_ast.TernaryOp(
            cn.ident(flag), _carried(early, early.args.exprs[index]), args[index]
        )
        body.insert(-2, cn.decl(flag, "uint8_t", cn.const(0)))
        return


def result_pieces(definitions, result_type):
    """Propagate the entry's result type down returned calls to extracted helpers.

    The reducer also creates helpers for control flow. Those return scalar
    exit codes even when the original function returns a record.
    """
    pieces = {fd.decl.name: fd for fd in definitions[:-1] if not is_helper(fd)}
    todo = [definitions[-1]]
    while todo and pieces:
        for st in cs.walk(todo.pop().body.block_items):
            if isinstance(st, c_ast.Return) and isinstance(st.expr, c_ast.FuncCall):
                name = st.expr.name.name
                if name in pieces:
                    fd = pieces.pop(name)
                    fd.decl.type.type = cn.type_decl(result_type, name)
                    todo.append(fd)


def _forward_record(body, end, records, changes):
    """Replace a call, its ordered field copies and identical return by a tail call."""
    literal = body[end].expr
    if not isinstance(literal, c_ast.CompoundLiteral):
        return
    tag = tuple(literal.type.type.type.names)
    fields = records.get(tag)
    if not fields or end <= len(fields) or len(literal.init.exprs) != len(fields):
        return
    start = end - len(fields) - 1
    base = body[start]
    if not (
        isinstance(base, c_ast.Decl)
        and isinstance(base.init, c_ast.FuncCall)
        and isinstance(base.type, c_ast.TypeDecl)
        and tuple(base.type.type.names) == tag
    ):
        return
    for decl, value, field in zip(body[start + 1 : end], literal.init.exprs, fields, strict=True):
        if not (
            isinstance(decl, c_ast.Decl)
            and isinstance(value, c_ast.ID)
            and decl.name == value.name
            and isinstance(decl.init, c_ast.StructRef)
            and decl.init.type == "."
            and isinstance(decl.init.name, c_ast.ID)
            and decl.init.name.name == base.name
            and decl.init.field.name == field
        ):
            return
    for i in range(start, end):
        changes[id(body), i] = []
    changes[id(body), end] = [c_ast.Return(base.init, base.coord)]


def prune_projections(items, result_types=None):
    """Drop unused fields copied from local result records after function splitting.
    Keep the call for its effects even if no field survives.
    """
    records = {
        tuple(tag.split()): [name for name, _ in fields]
        for fields, tag in (result_types or {}).items()
    }
    mentions = cs.mentions(items)
    changes, projected, calls = {}, set(), {}
    for body, i, st in cs.positions(items):
        if isinstance(st, c_ast.Return):
            _forward_record(body, i, records, changes)
        if not isinstance(st, c_ast.Decl):
            continue
        spot = id(body), i
        init = st.init
        if isinstance(init, c_ast.FuncCall):
            calls[st.name] = spot, init
        elif (
            isinstance(init, c_ast.StructRef)
            and init.type == "."
            and isinstance(init.name, c_ast.ID)
            and mentions[st.name] == 1
        ):
            changes[spot] = []
            projected.add(init.name.name)
            mentions[init.name.name] -= 1
    for name in projected & calls.keys():
        if mentions[name] == 1:
            spot, call = calls[name]
            changes[spot] = [call]
    return cs.put(items, changes) if changes else items


def zeroed(items):
    """Initialize to zero, in place, each declaration of statement list ``items`` and those
    nested in it without an initializer whose variable may be read before it is set."""
    pending = {}
    for i, st in enumerate(items):
        if isinstance(st, c_ast.Decl) and st.init is None:
            pending[st.name] = st
            continue
        if pending:
            for name in cs.unassigned(items[i:], pending):
                pending[name].init = cn.const(0)
            pending.clear()
        for sub in cs.children(st):
            zeroed(sub)


def goto_edges(nodes):
    """The machine-code edges of the ``goto`` statements of ``nodes``."""
    tops = nodes if isinstance(nodes, list) else [nodes]
    return [
        e
        for top in tops
        for n in cn.walk(top)
        if isinstance(n, c_ast.Goto) and isinstance(n.coord, cn.Prov) and n.coord.edges
        for e in n.coord.edges
    ]


def signed_words(nodes):
    """The arrays ``{"low", "high"}`` of each word of ``nodes`` a signed byte is added to."""
    out = []
    for x in (x for node in nodes for x in cn.walk(node)):
        if isinstance(x, c_ast.BinaryOp) and x.op == "+" and cn.cast_type(x.right) == "int8_t":
            cells = [y.name for y in cn.walk(x.left) if isinstance(y, c_ast.ArrayRef)]
            if len(cells) == 2 and all(isinstance(y, c_ast.ID) for y in cells):
                out.append({"low": cells[1].name, "high": cells[0].name})
    return out


def shared_jump(arms):
    """``(arms, [jump])`` without the jump every arm of a statement ends with, which then
    follows the statement once; else ``(arms, [])``."""
    last = arms[0][-1] if arms[0] else None
    if not isinstance(last, JUMPS) or any(not a or cn.key(a[-1]) != cn.key(last) for a in arms):
        return arms, []
    cn.agree([last], *([a[-1]] for a in arms[1:]))
    return [a[:-1] for a in arms], [last]


def calling(node, value):
    """A copy of constant ``node`` that is the named value ``value``."""
    out = copy.copy(node)
    out.coord = cn.Prov("", 0, called=value)
    return out


def merge_tails(items):
    """``items`` where an ``if`` without ``else`` whose branch ends with the statements that
    follow it (which jump away) ends before them."""
    out = []
    for st in reversed(items):
        n = len(out)
        if isinstance(st, c_ast.If) and not cs.block(st.iffalse) and cs.ends_in_jump(out[:1]):
            then = cs.block(st.iftrue)
            if cn.key(then[-n:]) == cn.key(out[::-1]):
                cn.agree(out[::-1], then[-n:])
                if len(then) == n:
                    continue
                st = cs.rebuild(st, [then[:-n], []])
        out.append(st)
    return out[::-1]


def strip_continue(body):
    """``body`` without ``continue`` statements in its tail position."""
    if not body:
        return body
    last = body[-1]
    if isinstance(last, c_ast.Continue):
        return strip_continue(body[:-1])
    if isinstance(last, c_ast.If):
        arms = [strip_continue(cs.block(last.iftrue)), strip_continue(cs.block(last.iffalse))]
        return body[:-1] + [cs.rebuild(last, arms)]
    return body


def continues(items):
    """Whether ``items`` hold a ``continue`` of the enclosing loop."""
    for st in items:
        if isinstance(st, c_ast.Continue):
            return True
        if isinstance(st, (c_ast.If, c_ast.Switch)) and any(map(continues, cs.children(st))):
            return True
    return False


def fold(defs):
    """``([[node]], {name: final name})``: ``defs`` ``[(name, [node])]`` with each set of
    functions whose definitions are the same up to their own name and the functions they call
    (merged so far) kept once, until none is left, then renumbered ``f1, f2, ...``."""
    nodes = dict(defs)
    rep = {n: n for n in nodes}
    while True:
        groups = {}
        for n in (n for n, _ in defs if rep[n] == n):
            names = {m: rep[m] for m in rep if _numbered(m)}
            names.update({n: "f0"} if _numbered(n) else {})
            groups.setdefault(cn.key(nodes[n], names), []).append(n)
        merged = [(v[0], x) for v in groups.values() for x in v[1:]]
        for keep, x in merged:
            rep[x] = keep
            cn.agree(nodes[keep], nodes[x])
        if not merged:
            break
    kept = sorted((n for n in nodes if rep[n] == n and _numbered(n)), key=lambda n: int(n[1:]))
    name = {n: f"f{i}" for i, n in enumerate(kept, 1)}
    name.update({n: name.get(rep[n], rep[n]) for n in nodes})
    keep = [xs for n, xs in defs if rep[n] == n]
    cn.rename([x for xs in keep for x in xs], name)
    return keep, name


def _numbered(n):
    """Whether ``n`` is a lifted function's name, ``f`` and its number."""
    return n[:1] == "f" and n[1:].isdigit()

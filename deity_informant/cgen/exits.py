"""Structured exits on the final statement lists of a reduced C function."""

from __future__ import annotations

from pycparser import c_ast as c
from wayward_eagle.c import ints, query as cq, stmt as cs

from . import cnodes as cn


def _targets(items, end, labels, jumps, brk=None, cont=None):
    """Index labels and the destinations of implicit and structured exits."""
    for st in reversed(items):
        if isinstance(st, c.Label):
            labels[st.name] = end
            continue
        if isinstance(st, c.Goto):
            jumps[st] = end, brk, cont
        elif isinstance(st, c.If):
            for sub in cs.children(st):
                _targets(sub, end, labels, jumps, brk, cont)
        elif isinstance(st, cs.LOOPS):
            entry = (
                isinstance(st, c.While)
                or isinstance(st, c.For)
                and st.init is None
                and st.next is None
            )
            step = st if entry else object()
            _targets(cs.block(st.stmt), step, labels, jumps, end, step)
        elif isinstance(st, c.Switch):
            after = end
            for sub in reversed(cs.children(st)):
                _targets(sub, after, labels, jumps, end, cont)
                after = object()
        elif isinstance(st, c.Break):
            end = brk
            continue
        elif isinstance(st, c.Continue):
            end = cont
            continue
        end = st


def _direct(items, end):
    """Replace jumps having the same continuation as a local control transfer."""
    labels, jumps, changes = {}, {}, {}
    _targets(items, end, labels, jumps)
    for jump, (after, brk, cont) in jumps.items():
        dest = labels[jump.name]
        if dest is after:
            changes[jump] = []
        elif dest is brk:
            changes[jump] = [c.Break(jump.coord)]
        elif dest is cont:
            changes[jump] = [c.Continue(jump.coord)]
        elif isinstance(dest, c.Return) and dest.expr is None:
            changes[jump] = [c.Return(None, jump.coord)]
    return changes


def _rewrite(items, changes):
    out = []
    for st in items:
        if st in changes:
            out.extend(changes[st])
            continue
        sub = cs.children(st)
        if sub:
            children = [_rewrite(b, changes) for b in sub]
            if isinstance(st, c.If) and not any(children):
                out.append(cn.void(st.cond))
                continue
            st = cs.rebuild(st, children)
        out.append(st)
    return out


def _movable(tail, dest, rest):
    """Moving a single-entry suffix must preserve scope and jump bindings."""
    if cs.labels(tail):
        return False
    names = {x.name for x in tail if isinstance(x, c.Decl)}
    hidden = {x.name for x in cq.walk(dest) if isinstance(x, c.Decl)}
    return not names.intersection(
        cs.names_in(rest) | cq.addressed(cs.braced(tail))
    ) and not hidden.intersection(cs.names_in(tail) | names)


def _into_loop(st, tail, name):
    """The unique break of an unconditional loop can take its fallthrough code."""
    if (
        not isinstance(st, cs.LOOPS)
        or st.cond is not None
        and not (isinstance(st.cond, c.Constant) and st.cond.value == "1")
    ):
        return None
    body = cs.block(st.stmt)
    if not cs.gotos(body)[name]:
        return None
    stops = [x for x in cs.walk(body, (*cs.LOOPS, c.Switch)) if isinstance(x, c.Break)]
    if len(stops) != 1 or any(isinstance(x, (c.Break, c.Continue)) for x in cs.walk(tail)):
        return None
    stop = stops[0]
    return cs.rebuild(st, [_rewrite(body, {stop: [*tail, stop]})])


def _into_arm(st, tail, name):
    """Keep the skipped suffix in the opposite arm, without copying it."""
    arms = cs.children(st)
    for k, arm in enumerate(arms):
        if arm and cs.is_goto(arm[-1], name) and not cs.ends_in_jump(arms[1 - k]):
            arms[k] = arm[:-1]
            arms[1 - k] = [*arms[1 - k], *tail]
            if not arms[0]:
                return c.If(cs.negate(st.cond), cs.braced(arms[1]), None, st.coord)
            return cs.rebuild(st, arms)
    return None


def _move(items):
    """Find an arm skipping a single-entry section, or a loop leaving past one."""
    at = {st.name: i for i, st in enumerate(items) if isinstance(st, c.Label)}
    for i, st in enumerate(items):
        for name in cs.gotos([st]) if at else ():
            j = at.get(name, 0)
            if j <= i + 1:
                continue
            tail = items[i + 1 : j]
            if not _movable(tail, st, items[j:]):
                continue
            into = _into_arm if isinstance(st, c.If) else _into_loop
            if (moved := into(st, tail, name)) is not None:
                return [*items[:i], moved, *items[j:]]
        for j, sub in enumerate(cs.children(st)):
            if (new := _move(sub)) is not None:
                lists = cs.children(st)
                lists[j] = new
                return [*items[:i], cs.rebuild(st, lists), *items[i + 1 :]]
    return None


def simplify(fd):
    """Remove redundant edges and put skipped code on its sole path."""
    items = fd.body.block_items
    if not items or not cs.gotos(items):
        return
    end = c.Return(None) if cq.is_void(fd.decl.type.type) else object()
    while True:
        changes = _direct(items, end)
        if changes:
            items = _rewrite(items, changes)
        used = cs.gotos(items)
        unused = {x: [] for x in cs.walk(items) if isinstance(x, c.Label) and x.name not in used}
        if unused:
            items = _rewrite(items, unused)
        moved = None if changes else _move(items)
        if moved is not None:
            items = moved
        elif not changes:
            break
    fd.body.block_items = items


def _signals(returns):
    """Binary result sets closed under tail calls between outlined pieces."""
    known = {}

    def values(name):
        if name not in known:
            known[name] = None
            codes = set()
            for ret in returns.get(name, ()):
                expr = ret.expr
                if isinstance(expr, c.FuncCall):
                    forwarded = values(cq.callee(expr))
                    if not forwarded:
                        return None
                    codes.update(forwarded)
                else:
                    token = expr.name if isinstance(expr, c.ID) else getattr(expr, "value", None)
                    if token not in ("0", "1"):
                        return None
                    codes.add(token)
            known[name] = codes
        return known[name]

    return {name: values(name) for name in returns}


def predicates(functions):
    """Recover exit signals, dropping a constant result used only for an exit test."""
    returns = {
        f.decl.name: [x for x in cs.walk(f.body.block_items or []) if isinstance(x, c.Return)]
        for f in functions[:-1]
        if cn.is_byte(f.decl.type.type)
    }
    if not returns:
        return
    codes = _signals(returns)
    tests, uses = {}, {}
    for fd in functions:
        for call in cq.calls(fd.body):
            uses.setdefault(cq.callee(call), set()).add(call)
        for st in cs.walk(fd.body.block_items or []):
            if (
                isinstance(st, c.If)
                and isinstance(st.cond, c.FuncCall)
                and not cs.block(st.iffalse)
            ):
                yes = cs.block(st.iftrue)
                if len(yes) == 1 and isinstance(yes[0], c.Return):
                    tests.setdefault(cq.callee(st.cond), []).append(st)
    changes = {}
    for fd in functions[:-1]:
        name = fd.decl.name
        if not codes.get(name) or name not in tests:
            continue
        tests_only = {st.cond for st in tests[name]} == uses[name]
        if (
            len(codes[name]) == 1
            and tests_only
            and all(not isinstance(r.expr, c.FuncCall) for r in returns[name])
        ):
            fd.decl.type.type = cn.type_decl("void", name)
            for ret in returns[name]:
                ret.expr = None
            for st in tests[name]:
                changes[st] = [st.cond, *cs.block(st.iftrue)] if "1" in codes[name] else [st.cond]
        else:
            fd.decl.type.type = cn.type_decl("_Bool", name)
    if changes:
        for fd in functions:
            fd.body.block_items = _rewrite(fd.body.block_items or [], changes)


def _countdown(st):
    """A byte visiting the closed interval [0,n] in descending order."""
    if not (isinstance(st.init, c.DeclList) and len(st.init.decls) == 1):
        return
    var = st.init.decls[0]
    test, step = st.cond, st.next
    if not (
        cn.is_byte(var.type)
        and not var.type.quals
        and isinstance(var.init, c.Constant)
        and isinstance(test, c.BinaryOp)
        and test.op == "<"
        and isinstance(test.left, c.ID)
        and test.left.name == var.name
        and isinstance(test.right, c.Constant)
    ):
        return
    start, bound = ints.literal(var.init, 16), ints.literal(test.right, 16)
    if not start or not bound or not 0 < bound[0] < 256 or bound[0] != start[0] + 1:
        return
    target = cn.ident(var.name)
    earlier, step = (
        (step.exprs[:-1], step.exprs[-1]) if isinstance(step, c.ExprList) else ([], step)
    )
    if cn.key(step) != cn.key(cn.assign(target, cn.binop("-", target, cn.const(1)))):
        return
    if cs.labels(cs.block(st.stmt)) or any(
        var.name in cq.writes(x) | cq.addressed(x) for x in [st.stmt, *earlier]
    ):
        return
    var.init = test.right
    st.cond = c.UnaryOp("p--", test.left, test.coord)
    st.next = c.ExprList(earlier) if len(earlier) > 1 else next(iter(earlier), None)


def readable(st, types):
    """Restore signed-byte comparisons and closed countdowns on local values."""
    if isinstance(st, c.For):
        _countdown(st)
    if not isinstance(st, c.If) or not isinstance(st.cond, c.BinaryOp) or st.cond.op != "&&":
        return
    a, b = st.cond.left, st.cond.right
    if not (
        isinstance(a, c.BinaryOp)
        and a.op == "!="
        and isinstance(a.left, c.ID)
        and cn.is_byte(types.get(a.left.name))
        and not types[a.left.name].quals
        and isinstance(b, c.BinaryOp)
        and b.op == ">="
        and cn.cast_type(b.left) == "int8_t"
        and cn.key(a.left) == cn.key(b.left.expr)
        and cn.key(a.right) == cn.key(b.right) == cn.key(cn.const(0))
    ):
        return
    st.cond = c.BinaryOp(">", b.left, b.right, st.cond.coord)

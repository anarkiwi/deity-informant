"""Availability of little-endian pointers held in nonvolatile two-byte regions."""

from collections import Counter, defaultdict

from pycparser import c_ast as c
from wayward_eagle.c import flow, query as q

from . import cnodes as cn


def words(pairs):
    """Map either operand order of each byte assembly to its region."""
    result = {}
    for pair in pairs:
        low = cn.index(pair, cn.const(0))
        high = cn.binop("<<", cn.cast("uint16_t", cn.index(pair, cn.const(1))), cn.const(8))
        for a, b in ((low, high), (high, low)):
            result[cn.key(cn.binop("|", a, b))] = pair
    return result


def _clobber(node, fields):
    """Only promoted fields and scalar lvalues are known disjoint from region storage."""
    lv = q.stored(node)
    if lv is None or isinstance(lv, c.ID):
        return False
    return not (isinstance(lv, c.ArrayRef) and isinstance(lv.name, c.ID) and lv.name.name in fields)


def _preserving(functions, fields):
    """Exclude transitive callers of unknown code or potential region writers."""
    callers = defaultdict(set)
    unsafe = set()
    for name, fn in functions.items():
        for node in q.walk(fn.body):
            if _clobber(node, fields):
                unsafe.add(name)
            elif isinstance(node, c.FuncCall):
                callee = q.callee(node)
                if callee in functions:
                    callers[callee].add(name)
                else:
                    unsafe.add(name)
    todo = list(unsafe)
    while todo:
        for caller in callers[todo.pop()] - unsafe:
            unsafe.add(caller)
            todo.append(caller)
    return functions.keys() - unsafe


def _immutable(fn):
    """Unique automatic words whose value cannot change after initialization."""
    names = Counter()
    excluded = q.addressed(fn.body)
    candidates = {}
    for x in q.walk(fn):
        if isinstance(x, c.Decl):
            names[x.name] += 1
            if (
                x.init
                and not x.storage
                and not x.quals
                and cn.key(x.type) == cn.key(cn.type_decl("uint16_t", x.name))
            ):
                candidates[x.name] = x
        elif isinstance(lv := q.stored(x), c.ID):
            excluded.add(lv.name)
    return {n: d for n, d in candidates.items() if names[n] == 1 and n not in excluded}


def _scopes(body, bits, vertices):
    """Visible definitions at each evaluation, including entries through labels."""
    scopes = {}

    def visit(node, visible):
        if isinstance(node, c.Label):
            scopes[node] = visible
        if node in vertices:
            scopes[node] = scopes.get(node, visible) & visible
            return
        for _, child in node.children():
            visit(child, visible)
            if isinstance(node, c.Compound):
                visible |= bits.get(child, 0)

    visit(body, 0)
    return scopes


def _pair(expr, keys):
    return keys.get(cn.key(expr)) if isinstance(expr, c.BinaryOp) and expr.op == "|" else None


def _operation(expr, op):
    return isinstance(expr, c.BinaryOp) and expr.op == op


def _low(expr, stable):
    """Low byte of a lifted sum of packed words, expressed over ordinary scalars."""
    if isinstance(expr, c.ID) and expr.name in stable:
        return expr.name
    if (
        _operation(expr, "|")
        and _operation(expr.left, "<<")
        and cn.key(expr.left.right) == cn.key(cn.const(8))
    ):
        return _low(expr.right, stable)
    if _operation(expr, "+"):
        a, b = _low(expr.left, stable), _low(expr.right, stable)
        if a and b:
            return (a, b)
    return None


def _stores(items, local, stable, pairs):
    """Generate equality after low store, word sum, high extraction and high store."""
    for i, last in enumerate(items):
        if i < 3 or not isinstance(last, c.Assignment) or last.op != "=":
            continue
        target = last.lvalue
        if not isinstance(target, c.ArrayRef) or not isinstance(target.name, c.ID):
            continue
        pair = target.name.name
        if pair not in pairs or cn.key(target.subscript) != cn.key(cn.const(1)):
            continue
        low, word, high = items[i - 3 : i]
        if not (
            isinstance(low, c.Assignment)
            and low.op == "="
            and cn.key(low.lvalue) == cn.key(cn.index(pair, cn.const(0)))
            and word in local
            and high in local
        ):
            continue
        if cn.key(last.rvalue) != cn.key(cn.ident(high.name)) or cn.key(high.init) != cn.key(
            cn.binop(">>", cn.ident(word.name), cn.const(8))
        ):
            continue
        if any(q.stored(x) is not None or isinstance(x, c.FuncCall) for x in q.walk(word.init)):
            continue
        if any(isinstance(x, (c.FuncCall, c.UnaryOp, c.Assignment)) for x in q.walk(low.rvalue)):
            continue
        value = _low(low.rvalue, stable)
        if value and value == _low(word.init, stable):
            yield last, word, pair


def _definitions(fn, keys, scalars):
    blocks = [n.block_items for n in q.walk(fn.body) if isinstance(n, c.Compound) and n.block_items]
    declarations = set(_immutable(fn).values())
    local = [d for items in blocks for d in items if d in declarations]
    defs = [(d, d, pair) for d in local if (pair := _pair(d.init, keys))]
    local = set(local)
    if not defs:
        return []
    pairs = {pair for _, _, pair in defs}
    stable = set(scalars)
    for x in q.walk(fn):
        if isinstance(x, c.Decl) and x.name and not x.quals and isinstance(x.type, c.TypeDecl):
            stable.add(x.name)
    for items in blocks:
        defs.extend(_stores(items, local, stable, pairs))
    return defs


def _available(body, defs, fields, safe):
    """Intersect reaching word equalities at joins, including loop backedges."""
    cfg = flow.build(body)
    bits = {site: 1 << i for i, (site, _, _) in enumerate(defs)}
    visible = _scopes(body, {d: bits[site] for site, d, _ in defs}, set(cfg.nodes))
    universe = (1 << len(defs)) - 1
    gen, kill = [0] * len(cfg.nodes), [0] * len(cfg.nodes)
    for i in cfg.order:
        node = cfg.nodes[i]
        if node is None:
            if isinstance(cfg.origin[i], c.Label):
                kill[i] = universe & ~visible[cfg.origin[i]]
            continue
        gen[i] = bits.get(node, 0)
        if any(
            _clobber(x, fields) or isinstance(x, c.FuncCall) and q.callee(x) not in safe
            for x in q.walk(node)
        ):
            kill[i] = universe
    before, _ = flow.solve(cfg, gen, kill, universe)
    counts = Counter(q.walk(body))
    return {
        node: before[i] & visible.get(node, 0)
        for i, node in enumerate(cfg.nodes)
        if node is not None and not kill[i] and counts[node] == 1
    }


def _substitute(node, mask, defs, keys):
    known = {}
    for i in flow.bits(mask):
        _, d, pair = defs[i]
        known.setdefault(pair, d.name)

    def replace(x):
        name = known.get(_pair(x, keys))
        return cn.ident(name) if name else None

    return q.replaced(node, replace)


def _rewrite(fn, keys, fields, safe, scalars):
    defs = _definitions(fn, keys, scalars)
    if not defs:
        return
    changes, copies = {}, {}
    for node, mask in _available(fn.body, defs, fields, safe).items():
        if not mask:
            continue
        new = _substitute(node, mask, defs, keys)
        if new is not node:
            changes[node] = new
            if (
                isinstance(node, c.Decl)
                and isinstance(new.init, c.ID)
                and any(node is d for _, d, _ in defs)
            ):
                copies[node.name] = new.init.name
    if changes:
        fn.body = q.replaced(fn.body, changes.get)
        _drop_copies(fn.body, copies)


def _drop_copies(body, copies):
    """Remove redundant declarations of immutable words in compound statements."""
    if not copies:
        return
    for block in q.walk(body):
        if isinstance(block, c.Compound) and block.block_items:
            block.block_items = [
                x for x in block.block_items if not (isinstance(x, c.Decl) and x.name in copies)
            ]
    for name, source in copies.items():
        while source in copies:
            source = copies[source]
        copies[name] = source
    cn.rename([body], copies)


def propagate(nodes, pairs, fields, scalars=()):
    """Reuse a known word only if all incoming paths preserve its byte representation."""
    if not pairs:
        return
    keys = words(pairs)
    functions = {fn.decl.name: fn for fn in nodes if isinstance(fn, c.FuncDef)}
    safe = _preserving(functions, fields)
    for fn in functions.values():
        if pairs.intersection(q.reads(fn.body)):
            _rewrite(fn, keys, fields, safe, scalars)

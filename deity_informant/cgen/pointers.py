"""Availability of little-endian pointers held in nonvolatile two-byte regions."""

from collections import Counter, defaultdict
from dataclasses import dataclass

import networkx as nx

from pycparser import c_ast as c
from wayward_eagle.c import flow, query as q, stmt

from . import cnodes as cn, indices


def _word(pair):
    low = cn.index(pair, cn.const(0))
    high = cn.binop("<<", cn.cast("uint16_t", cn.index(pair, cn.const(1))), cn.const(8))
    return cn.binop("|", low, high)


def words(pairs):
    """Map either operand order of each byte assembly to its region."""
    result = {}
    for pair in pairs:
        word = _word(pair)
        result[cn.key(word)] = pair
        result[cn.key(cn.binop("|", word.right, word.left))] = pair
    return result


def _clobber(node, fields):
    """Only promoted fields and scalar lvalues are known disjoint from region storage."""
    lv = q.stored(node)
    if lv is None or isinstance(lv, c.ID):
        return False
    return not (isinstance(lv, c.ArrayRef) and isinstance(lv.name, c.ID) and lv.name.name in fields)


def _preserving(functions, fields, preserves):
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
                elif callee not in preserves:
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


def _split(items, i, local, taken):
    """Identify a stored high byte and the word it came from, named or inline."""
    value = items[i].rvalue
    if (
        _operation(value, ">>")
        and cn.key(value.right) == cn.key(cn.const(8))
        and cn.cast_type(value.left) == "uint16_t"
    ):
        name = stmt.fresh("word_" + items[i].lvalue.name.name, taken)
        return items[i - 1], cn.decl(name, "uint16_t", value.left.expr), True
    if i >= 3:
        low, word, high = items[i - 3 : i]
        if (
            word in local
            and high in local
            and cn.key(value) == cn.key(cn.ident(high.name))
            and cn.key(high.init) == cn.key(cn.binop(">>", cn.ident(word.name), cn.const(8)))
        ):
            return low, word, False
    return None


def _stores(items, local, stable, pairs, taken):
    """Generate word equality only when the low store matches modulo 256."""
    for i in range(len(items) - 1, 0, -1):
        last = items[i]
        if not isinstance(last, c.Assignment) or last.op != "=":
            continue
        target = last.lvalue
        if not isinstance(target, c.ArrayRef) or not isinstance(target.name, c.ID):
            continue
        pair = target.name.name
        if pair not in pairs or cn.key(target.subscript) != cn.key(cn.const(1)):
            continue
        parts = _split(items, i, local, taken)
        if not parts:
            continue
        low, word, inline = parts
        if not (
            isinstance(low, c.Assignment)
            and low.op == "="
            and cn.key(low.lvalue) == cn.key(cn.index(pair, cn.const(0)))
        ):
            continue
        if any(
            q.stored(x) is not None or isinstance(x, c.FuncCall)
            for e in (word.init, low.rvalue)
            for x in q.walk(e)
        ):
            continue
        value = _low(low.rvalue, stable)
        if value and value == _low(word.init, stable):
            if inline:
                taken.add(word.name)
                items.insert(i, word)
                last.rvalue = cn.binop(">>", cn.ident(word.name), cn.const(8))
            yield last, word, pair


def _repacked(defs, local):
    """A recombination of the immutable high and low parts equals the word."""
    rebuilt = {}
    for site, word, _ in defs:
        if isinstance(site, c.Assignment) and isinstance(site.rvalue, c.ID):
            high = cn.binop("<<", site.rvalue, cn.const(8))
            low = cn.cast("uint8_t", cn.ident(word.name))
            rebuilt[cn.key(cn.binop("|", high, low))] = word.name
    return {
        d.name: name
        for d in local
        if _operation(d.init, "|") and (name := rebuilt.get(cn.key(d.init)))
    }


def _definitions(fn, keys, scalars, pairs):
    blocks = [n.block_items for n in q.walk(fn.body) if isinstance(n, c.Compound) and n.block_items]
    declarations = set(_immutable(fn).values())
    local = [d for items in blocks for d in items if d in declarations]
    defs = [(d, d, pair) for d in local if (pair := _pair(d.init, keys))]
    local = set(local)
    stable = set(scalars)
    for x in q.walk(fn):
        if isinstance(x, c.Decl) and x.name and not x.quals and isinstance(x.type, c.TypeDecl):
            stable.add(x.name)
    taken = {x.name for x in q.walk(fn) if isinstance(x, (c.ID, c.Decl))}
    for items in blocks:
        defs.extend(_stores(items, local, stable, pairs, taken))
    _drop_copies(fn.body, _repacked(defs, local))
    return defs


@dataclass
class _State:
    """Words available before one evaluation, including any surviving entry values."""

    local: dict
    entry: bool


def _effects(node, fields, safe):
    calls = []
    for x in q.walk(node):
        if _clobber(x, fields):
            return True, ()
        if isinstance(x, c.FuncCall):
            calls.append(x)
    unsafe = [call for call in calls if q.callee(call) not in safe]
    if unsafe:
        return True, unsafe if len(unsafe) == 1 else ()
    return False, calls


def _available(body, defs, fields, safe, calls, noreturn):
    """Track an incoming word and local definitions in one must-analysis."""
    cfg = flow.build(body, noreturn=lambda call: q.callee(call) in noreturn)
    bits = {site: 1 << i for i, (site, _, _) in enumerate(defs)}
    visible = _scopes(body, {d: bits[site] for site, d, _ in defs}, set(cfg.nodes))
    entry = 1 << len(defs)
    universe = 2 * entry - 1
    gen, kill = [0] * len(cfg.nodes), [0] * len(cfg.nodes)
    gen[cfg.entry] = entry
    sites = {}
    for i in cfg.order:
        node = cfg.nodes[i]
        if node is None:
            if isinstance(cfg.origin[i], c.Label):
                kill[i] = universe & ~(entry | visible[cfg.origin[i]])
            continue
        gen[i] = bits.get(node, 0)
        invalid, sites[i] = _effects(node, fields, safe)
        if invalid:
            kill[i] = universe
    before, _ = flow.solve(cfg, gen, kill, universe)
    available = {}
    for i, targets in sites.items():
        node = cfg.nodes[i]
        local = {}
        for k in flow.bits(before[i] & visible.get(node, 0)):
            _, d, pair = defs[k]
            local.setdefault(pair, d.name)
        state = _State(local, bool(before[i] & entry))
        for call in targets:
            calls[call] = state
        if not kill[i]:
            available[node] = state
    return available


def _substitute(node, state, params, keys):
    def replace(x):
        pair = _pair(x, keys)
        name = state.local.get(pair) or (state.entry and params.get(pair))
        return cn.ident(name) if name else None

    return q.replaced(node, replace)


def _rewrite(fn, keys, defs, available, params):
    changes, copies = {}, {}
    for node, state in available.items():
        if not state.local and not (state.entry and params):
            continue
        new = _substitute(node, state, params, keys)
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


def _direct(nodes, functions):
    """Every call to a private function whose address never escapes."""
    incoming = defaultdict(list)
    private = {name for name, fn in functions.items() if "static" in fn.decl.storage}
    for node in nodes:
        direct = set()
        if isinstance(node, c.FuncDef):
            for call in q.calls(node.body):
                incoming[q.callee(call)].append((node.decl.name, call))
                direct.add(call.name)
        private.difference_update(
            x.name for x in q.walk(node) if isinstance(x, c.ID) and x not in direct
        )
    return {name: incoming[name] for name in private if incoming[name]}


def _forward(wanted, incoming, calls):
    """Minimize static word reads, then the number of parameter changes.

    A sink-side helper takes an argument. Leaving it on the source side costs its
    entry reads. A call from the source side into the sink side costs one read
    unless a local already supplies it. An invalidated entry cannot be forwarded.
    """
    source, sink = object(), object()
    graph = nx.DiGraph()
    graph.add_nodes_from((source, sink))
    pending = list(wanted)
    costs = Counter()
    while pending:
        key = pending.pop()
        if key in graph:
            continue
        graph.add_node(key)
        name, pair = key
        sites = incoming.get(name)
        if not sites or any(call not in calls for _, call in sites):
            graph.add_edge(source, key)
            continue
        for caller, call in sites:
            state = calls[call]
            if pair not in state.local:
                parent = (caller, pair) if state.entry else source
                costs[parent, key] += 1
                if parent is not source:
                    pending.append(parent)
    scale = len(graph) - 1
    for (parent, key), cost in costs.items():
        graph.add_edge(parent, key, capacity=scale * cost)
    for key in set(graph) - {source, sink}:
        if not graph.has_edge(source, key):
            graph.add_edge(source, key, capacity=0)
        edge = graph[source][key]
        if "capacity" in edge:
            edge["capacity"] += 1
        if wanted[key]:
            graph.add_edge(key, sink, capacity=scale * wanted[key])
    _, (_, forward) = nx.minimum_cut(graph, source, sink)
    return sorted(forward - {sink})


def _extend(decl, name):
    args = decl.type.args
    if not args or (
        len(args.params) == 1
        and isinstance(args.params[0], c.Typename)
        and q.spelled(args.params[0].type, "void")
    ):
        args = decl.type.args = c.ParamList([])
    args.params.append(cn.decl(name, "uint16_t"))


def _argument(sources, existing):
    """Reuse an immutable word parameter with the exact value at every call."""
    for i, param in existing:
        if all(
            isinstance(src, c.ID)
            and i < len(q.arguments(call))
            and cn.key(q.arguments(call)[i]) == cn.key(src)
            for call, src in sources
        ):
            return param.name
    return None


def _arguments(nodes, functions, calls, wanted):
    incoming = _direct(nodes, functions)
    params = defaultdict(dict)
    existing = defaultdict(list)
    for (name, i), param in indices.parameters(functions, "uint16_t").items():
        existing[name].append((i, param))
    forward = _forward(wanted, incoming, calls)
    extend = []
    for name, pair in forward:
        sites = incoming[name]
        if all(pair in calls[call].local for _, call in sites):
            sources = [(call, cn.ident(calls[call].local[pair])) for _, call in sites]
            reused = _argument(sources, existing[name])
            if reused:
                params[name][pair] = reused
                continue
        taken = {x.name for x in q.walk(functions[name]) if isinstance(x, (c.ID, c.Decl))}
        params[name][pair] = stmt.fresh("ptr_" + pair, taken)
        extend.append((name, pair))
    for name, pair in extend:
        sites = incoming[name]
        declarations = [functions[name].decl] + [
            x for x in nodes if isinstance(x, c.Decl) and x.name == name
        ]
        for decl in {d.type: d for d in declarations}.values():
            _extend(decl, params[name][pair])
        for caller, call in sites:
            state = calls[call]
            value = state.local.get(pair) or (state.entry and params[caller].get(pair))
            arg = cn.ident(value) if value else _word(pair)
            call.args = c.ExprList([*q.arguments(call), arg])
    return params


def propagate(nodes, pairs, fields, scalars=(), *, preserves=(), noreturn=()):
    """Reuse proven words locally and across direct calls to private helpers."""
    if not pairs:
        return
    keys = words(pairs)
    functions = {fn.decl.name: fn for fn in nodes if isinstance(fn, c.FuncDef)}
    safe = _preserving(functions, fields, set(preserves) | set(noreturn)) | set(preserves)
    calls, plans, wanted = {}, {}, Counter()
    for name, fn in functions.items():
        fn.body = q.clone(fn.body)
        defs = _definitions(fn, keys, scalars, pairs)
        available = _available(fn.body, defs, fields, safe, calls, noreturn)
        plans[name] = defs, available
        for site, _, pair in defs:
            if site in available and available[site].entry and pair not in available[site].local:
                wanted[name, pair] += 1
    params = _arguments(nodes, functions, calls, wanted)
    for name, fn in functions.items():
        _rewrite(fn, keys, *plans[name], params[name])

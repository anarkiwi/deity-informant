"""Recover element indices passed as byte offsets between private C functions."""

from collections import defaultdict
from os.path import commonprefix

from networkx.utils import UnionFind
from pycparser import c_ast
from wayward_eagle.c import query as cq, stmt
from wayward_eagle.c.ints import literal

from . import cnodes as cn


def literal_value(node):
    """Integer value of a literal index or offset, or None for other expressions."""
    if isinstance(node, c_ast.Constant) and (got := literal(node, 16)) is not None:
        return got[0]
    return None


def parameters(funcs, ctype):
    """Immutable scalar parameters of generated, directly called functions."""
    params = {}
    for name, f in funcs.items():
        if "static" not in f.decl.storage:
            continue
        skip = cq.writes(f.body) | cq.addressed(f.body)
        skip.update(d.name for d in cq.walk(f.body) if isinstance(d, c_ast.Decl))
        args = f.decl.type.args
        for i, p in enumerate(args.params if args else ()):
            if (
                isinstance(p, c_ast.Decl)
                and p.name
                and p.name not in skip
                and cq.spelled(p.type, ctype)
            ):
                params[name, i] = p
    return params


def _sources(funcs, params, keys):
    """Group parameters connected by unchanged forwarding, gathering all entry values."""
    groups = UnionFind(params)
    actuals = []
    for name, f in funcs.items():
        for call in cq.calls(f.body):
            for i, arg in enumerate(cq.arguments(call)):
                dest = (cq.callee(call), i)
                if dest not in params:
                    continue
                src = keys.get((name, arg.name)) if isinstance(arg, c_ast.ID) else None
                if src is not None:
                    groups.union(src, dest)
                actuals.append((dest, call, i, src))
    return groups, actuals


def _operations(body, registers):
    """Uses converting an offset to an index, or indexing a named hardware group."""
    for op in cq.walk(body):
        if not isinstance(op, c_ast.BinaryOp):
            continue
        a, b = op.left, op.right
        if op.op == "/" and isinstance(a, c_ast.ID):
            yield a.name, literal_value(b), op, None
        if op.op == "+" and isinstance(b, c_ast.ID) and isinstance(a, c_ast.FuncCall):
            reg = registers.get(cq.callee(a))
            if reg and reg.stride and a.args and literal_value(a.args.exprs[0]) == 0:
                yield b.name, reg.stride, op, reg.name


def normalize(nodes, registers):
    """Change a closed group of offsets to indices if every input is a multiple
    of the register stride. Retain an offset local for uses in byte coordinates.
    """
    if not any(r.stride for r in registers.values()):
        return []
    funcs = {f.decl.name: f for f in nodes if isinstance(f, c_ast.FuncDef)}
    params = parameters(funcs, "uint8_t")
    keys = {(n, p.name): (n, i) for (n, i), p in params.items()}
    groups, actuals = _sources(funcs, params, keys)
    values, strides, divisors = defaultdict(set), defaultdict(set), defaultdict(set)
    for dest, call, i, src in actuals:
        if src is None:
            values[groups[dest]].add(literal_value(call.args.exprs[i]))
    uses = defaultdict(list)
    for name, f in funcs.items():
        for var, k, op, reg in _operations(f.body, registers):
            key = keys.get((name, var))
            if key is not None:
                (strides if reg else divisors)[groups[key]].add(k)
                uses[key].append((op, k, reg))
    hardware = defaultdict(set)
    for key, ops in uses.items():
        hardware[groups[key]].update(reg for _, _, reg in ops if reg)
    chosen = {}
    for root, ks in strides.items():
        if len(ks) != 1:
            continue
        k = next(iter(ks))
        vs = values[root]
        if (
            k > 1
            and k in divisors[root]
            and vs
            and all(x is not None and 0 <= x <= 255 and x % k == 0 for x in vs)
        ):
            chosen[root] = k
    if not chosen:
        return []
    names = {}
    for (name, i), p in params.items():
        if groups[name, i] in chosen:
            names[name, i] = "index_" + p.name
    for dest, call, i, src in actuals:
        if dest in names:
            call.args.exprs[i] = (
                cn.ident(names[src])
                if src
                else cn.const(literal_value(call.args.exprs[i]) // chosen[groups[dest]])
            )
    records = []
    for key, index in names.items():
        name, i = key
        p, f = params[key], funcs[name]
        root = groups[key]
        stride = chosen[root]
        subs = {
            op: cn.call(reg, cn.ident(index)) if reg else cn.ident(index)
            for op, k, reg in uses[key]
            if k == stride
        }
        f.body = cq.replaced(f.body, subs.get)
        old = p.name
        p.name = p.type.declname = index
        raw = old in cq.reads(f.body)
        if raw:
            scale = cn.binop("*", cn.const(stride), cn.ident(index))
            f.body.block_items.insert(0, cn.decl(old, "uint8_t", scale))
        records.append(
            {
                "function": name,
                "parameter": i,
                "offset": old,
                "index": index,
                "stride": stride,
                "inputs": sorted(values[root]),
                "registers": sorted(hardware[root]),
                "uses": len(subs),
                "raw": raw,
            }
        )
    return records


def field_names(nodes, records, fields):
    """Name fields indexed by one register family after its shared hardware prefix."""
    if not records:
        return {}
    groups = {}
    for r in records:
        prefix = commonprefix(r["registers"]).rpartition("_")[0].lower()
        groups[r["function"], r["index"]] = prefix
    families = defaultdict(set)
    for f in nodes:
        if not isinstance(f, c_ast.FuncDef):
            continue
        for _, base, arg in cq.subscripts(f.body):
            if isinstance(base, c_ast.ID) and base.name in fields and isinstance(arg, c_ast.ID):
                family = groups.get((f.decl.name, arg.name))
                if family:
                    families[base.name].add(family)
    return {
        name: f"{next(iter(tags))}_state{name[1:]}"
        for name, tags in families.items()
        if len(tags) == 1
    }


def _field_word(low, high, index):
    upper = cn.cast("uint16_t", cn.index(high, cn.ident(index)))
    return cn.binop("|", cn.index(low, cn.ident(index)), cn.binop("<<", upper, cn.const(8)))


def field_words(nodes, adjacent):
    """Share little-endian reads of adjacent, nonvolatile promoted fields."""
    funcs = {n.decl.name: n for n in nodes if isinstance(n, c_ast.FuncDef)}
    indices = defaultdict(set)
    for (name, _), p in parameters(funcs, "uint8_t").items():
        if not p.quals:
            indices[name].add(p.name)
    sites = defaultdict(list)
    for name, fn in funcs.items():
        for expr in cq.walk(fn.body):
            if not isinstance(expr, c_ast.BinaryOp) or expr.op != "|":
                continue
            for low, shift in ((expr.left, expr.right), (expr.right, expr.left)):
                if not (
                    isinstance(low, c_ast.ArrayRef)
                    and isinstance(low.name, c_ast.ID)
                    and isinstance(low.subscript, c_ast.ID)
                    and low.subscript.name in indices[name]
                ):
                    continue
                base, index = low.name.name, low.subscript.name
                high = adjacent.get(base)
                if high and cn.key(shift) == cn.key(_field_word(base, high, index).right):
                    sites[base].append((name, expr, index))
    changes, helpers, records = defaultdict(dict), [], []
    taken = set(funcs)
    for base, uses in sites.items():
        if len({name for name, _, _ in uses}) < 2:
            continue
        high = adjacent[base]
        reader = stmt.fresh("read_" + base + "_word", taken)
        decl = cn.function(reader, "uint16_t", [("index", "uint8_t")], ("static",))
        helpers.append(cn.define(decl, [c_ast.Return(_field_word(base, high, "index"))]))
        for name, expr, index in uses:
            call = cn.call(reader, cn.ident(index))
            call.coord = expr.coord
            changes[name][expr] = call
        records.append({"function": reader, "low": base, "high": high, "reads": len(uses)})
    for name, subs in changes.items():
        funcs[name].body = cq.replaced(funcs[name].body, subs.get)
    nodes[:0] = helpers
    return records

"""Drop the values of a module nothing observes, over all of its functions at once.

MLIR's ``remove-dead-values`` takes a value as unused until something needs it, so a register
passed round loops and calls and never read goes. The parameters and results left are known by
the attribute :data:`AT`, their places in the register file.
"""

from __future__ import annotations

import re
from itertools import count

from . import mlir

AT, STAND, DECIDED, HELD = "cgen.at", "cgen.stand", "cgen.decided", "cgen.held"
PASS = (
    "mlir-opt",
    "--allow-unregistered-dialect",
    "--remove-dead-values",
    "--symbol-dce",
    *mlir.PRINT,
)
_AT = re.compile(rf"{re.escape(AT)} = (\d+)")
_HELD = re.compile(rf"(?:, )?{re.escape(HELD)} = \d+ : i64")
_TAGS = re.compile(r"(?:, )?(?:arg|res)_attrs = \[[^\]]*\]")
#: The branches by how many operands they take before those of their successors.
BRANCHES = {"cf.br": 0, "cf.cond_br": 1, "cf.switch": 1}
#: The mark of a copy, not of an operation :func:`_stand` keeps.
COPY = -1


def drop(funcs, top, prefix, discarded):
    """``(top, {name: (takes, gives, tables)})``: ``top`` without the values nothing observes.

    ``funcs`` are its functions, ``takes`` and ``gives`` the places of the parameters and
    results left, ``tables`` those over the copies. ``discarded(f, o)``: whether I/O call
    ``o`` is made for its value alone."""
    kept, fresh = [], count()
    alone = {
        id(o)
        for f in funcs
        for o in f.walk()
        if o.name == "arith.kfam" or o.name == "func.call" and discarded(f, o)
    }
    for f in funcs:
        if f.private:
            f.op.props += f", arg_attrs = {_places(f.takes)}, res_attrs = {_places(f.gives)}"
        for block in f.blocks:
            ops = []
            for o in block.ops:
                if id(o) in alone:
                    kept.append((o.name, o.props, o.attrs, f.ktabs.get(o.res[0])))
                    _stand(o, len(kept) - 1)
                elif o.name in BRANCHES:
                    ops += _copies(f, o, BRANCHES[o.name], fresh)
                ops.append(o)
            block.ops = ops
    top = mlir.parse(mlir.run(prefix, list(PASS), mlir.generic(top)))
    out = {}
    for op in top.regions[0][0].ops:
        if op.name == "func.func" and op.regions[0] and op.regions[0][0].ops:
            at = [_AT.findall(op.prop(k) or "") for k in ("arg_attrs", "res_attrs")]
            op.props = _TAGS.sub("", op.props).strip(", ")
            out[op.prop("sym_name")] = (*(list(map(int, x)) for x in at), _restore(op, kept))
    return top, out


def marked(funcs):
    """What the functions hold of their accesses by operation, ``(promoted, dropped, aware)``,
    each operation marked by its place among them to find it after :func:`drop`."""
    kept = []
    for f in funcs:
        for o in f.walk():
            what = f.promoted.get(id(o)), id(o) in f.dropped, id(o) in f.aware
            if any(what) or o.view_id is not None:
                mark = f"{HELD} = {len(kept)} : i64"
                o.props = ", ".join(filter(None, (o.props, mark)))
                o.attrs = ", ".join(filter(None, (o.attrs, mark)))
                kept.append((what, o.view_id))
    return kept


def unmarked(f, kept):
    """``(operation, what was held of it)`` of the operations :func:`marked` marked."""
    for o in f.walk():
        if o.prop(HELD) is not None:
            what, o.view_id = kept[o.int_prop(HELD)]
            o.props, o.attrs = (_HELD.sub("", x) for x in (o.props, o.attrs))
            yield o, what


def uncall(funcs, discarded):
    """Drop the calls of functions without effect none of whose results is used; whether there
    were any. A loop is an effect, as it may not end."""
    idle, before = set(), None
    while idle != before:
        before = set(idle)
        idle |= {f.name for f in funcs if f.private and not _effect(f, idle, discarded)}
    any_gone = False
    for f in funcs:
        used = {a for o in f.walk() for a in o.args}
        for block in f.blocks:
            ops = [o for o in block.ops if _callee(o) not in idle or used.intersection(o.res)]
            any_gone |= len(ops) < len(block.ops)
            block.ops = ops
    return any_gone


def _callee(o):
    return o.prop("callee")[1:] if o.name == "func.call" else None


def _effect(f, idle, discarded):
    """Whether calling ``f`` does more than make its results, given the ``idle`` functions."""
    return any(f.dominates(s, b.name) for b in f.blocks for s in b.ops[-1].succs) or any(
        o.name == "memref.store"
        or o.name == "func.call"
        and _callee(o) not in idle
        and not discarded(f, o)
        for o in f.walk()
    )


def _places(at):
    return "[" + ", ".join(f"{{{AT} = {i} : i64}}" for i in at) + "]"


def _copies(f, o, own, fresh):
    """The copies made of the operands of branch ``o``.

    The pass drops a block's unused argument only where no value passed for it has another
    use, and of a block it finds unreachable the values but not the calls: what a branch
    decides on comes from an operation it cannot evaluate."""
    made = []
    for i, v in enumerate(o.args):
        types = ((f.types[v],), (f.types[v],))
        made.append(mlir.Op("", [f"%copy{next(fresh)}"], [v], "", [], types, parent=o.parent))
        _stand(made[-1], COPY)
        if i < own:
            made[-1].name, made[-1].args, made[-1].types = DECIDED, [v], types
        o.args[i] = made[-1].res[0]
    return made


def _stand(o, n):
    """Make ``o`` an ``arith`` operation of its operand, which MLIR knows has no effect,
    marked ``n``."""
    (t,), (u,) = o.types
    a, b = (64 if x == "index" else int(x[1:]) for x in (t, u))
    o.name = "arith.ori" if a == b else "arith.extui" if a < b else "arith.trunci"
    if a == b:
        o.args, o.types = o.args * 2, ((t, t), (u,))
    o.attrs = o.props = f"{STAND} = {n} : i64"


def _restore(op, kept):
    """Put back in function ``op`` the operations and values :func:`_stand` took the place of;
    ``{value: table}`` of its tables over the copies."""
    same, tables = {}, {}
    for block in op.regions[0]:
        ops = []
        for o in block.ops:
            n = None if o.prop(STAND) is None else o.int_prop(STAND)
            if n == COPY:
                same[o.res[0]] = o.args[0]
                continue
            if n is not None:
                o.name, o.props, o.attrs, tables[o.res[0]] = kept[n]
                o.args, o.types = o.args[:1], (o.types[0][:1], o.types[1])
            ops.append(o)
        block.ops = ops
    for block in op.regions[0]:
        for o in block.ops:
            o.args = [same.get(a, a) for a in o.args]
    return tables


def _flag(f, column, seen):
    """A predicate computed from the same returned byte on every reachable exit."""
    sources, forms = [], set()
    for value in column:
        if f.types[value] != "i8":
            return None
        if ext := f.defining(value, "arith.extui"):
            op = f.defining(ext.args[0], "arith.cmpi")
        else:
            op = f.defining(value, "arith.shrui")
        if not op:
            return None
        byte, constant = op.args
        rhs = f.defining(constant, "arith.constant")
        if f.types[byte] != "i8" or not rhs or not ext and f.const_of(constant) != 7:
            return None
        sources.append(byte)
        forms.add((op.name, op.props, rhs.props))
    source = seen.get(tuple(sources))
    if source is None or len(forms) != 1:
        return None
    return source, *forms.pop()


def _recompute(f, call, spec, constants, ops):
    """Rebuild a returned predicate after its call without repeating the byte's producer."""
    source, name, props, rhs = spec
    operand = f.kop(constants, "arith.constant", [], "i8", None, props=rhs, prefix="%forward")
    prefix = f"%flag{len(f.types)}_"
    v = f.kop(
        ops,
        name,
        [call.res[source], operand],
        "i1" if name == "arith.cmpi" else "i8",
        call.pc,
        props=props,
        prefix=prefix,
    )
    if name == "arith.cmpi":
        return f.kop(ops, "arith.extui", [v], "i8", call.pc, prefix=prefix)
    return v


def _forwarded(f, through, columns):
    """Results recoverable from arguments, constants or earlier results on every exit."""
    seen = {}
    for i, column in enumerate(columns):
        values = set(column)
        if i in through:
            yield i, "argument", through[i]
        elif column in seen:
            yield i, "result", seen[column]
        elif all(f.defining(x, "arith.constant") for x in values):
            props = {f.defs[x].props for x in values}
            if len(props) == 1:
                yield i, "constant", props.pop()
        elif flag := _flag(f, column, seen):
            yield i, "flag", flag
        seen.setdefault(column, i)


def forward(funcs, through, columns):
    """Bypass proven call results. Dead-value elimination owns signature changes."""
    plans = {f.name: list(_forwarded(f, through[f.name], cols)) for f, cols in columns.items()}
    changed = False
    for f in funcs:
        sub, constants, after = {}, {}, {}
        for o in f.walk():
            for i, kind, source in plans.get(_callee(o), ()):
                v = o.res[i]
                if not f.users.get(v):
                    continue
                if kind == "flag":
                    sub[v] = _recompute(f, o, source, constants, after.setdefault(o, {}))
                elif kind == "constant":
                    sub[v] = f.kop(
                        constants,
                        "arith.constant",
                        [],
                        f.types[v],
                        None,
                        props=source,
                        prefix="%forward",
                    )
                else:
                    sub[v] = (o.args if kind == "argument" else o.res)[source]
        if sub:
            for call, ops in reversed(after.items()):
                block, at = f.where[id(call)]
                f.insert(block, list(ops.values()), at + 1)
            f.prepend(constants)
            f.substitute(sub)
            f.reindex()
            changed = True
    return changed

"""May-write summaries for generated C, projected onto tracked regions."""

from collections import defaultdict
from dataclasses import dataclass

from pycparser import c_ast as c
from wayward_eagle.c import flow, query as q
from wayward_eagle.c.ints import literal

from ..effects import Effects, propagate_writes


@dataclass
class Evaluation:
    writes: frozenset
    calls: tuple

    def modified(self, summaries, unknown):
        return self.writes.union(*(summaries.get(q.callee(x), unknown) for x in self.calls))


def offset(index):
    """Constant byte subscript, or None for a possible write anywhere in the array."""
    if isinstance(index, c.Constant) and (value := literal(index, 16)) is not None:
        return value[0]
    return None


def _evaluate(node, regions, unknown):
    writes, calls = set(), []
    for x in q.walk(node):
        if isinstance(x, c.FuncCall):
            calls.append(x)
        lv = q.stored(x)
        if lv is None or isinstance(lv, c.ID):
            continue
        if isinstance(lv, c.ArrayRef) and isinstance(lv.name, c.ID):
            name = lv.name.name
            at = offset(lv.subscript)
            if at is None or name not in regions:
                writes.update(regions.get(name, unknown))
            else:
                writes.update(regions[name].intersection(((name, at - 1), (name, at))))
        else:
            writes.update(unknown)
    return Evaluation(frozenset(writes), tuple(calls))


def _returning(cfg):
    """Reachable evaluations that can affect a returning caller."""
    seen, todo = {cfg.exit}, [cfg.exit]
    while todo:
        for i in cfg.pred[todo.pop()]:
            if i not in seen:
                seen.add(i)
                todo.append(i)
                yield i


def _transitive(graphs, sites, preserves, unknown):
    callers = defaultdict(set)
    writes = {name: frozenset() for name in preserves}
    for name, evaluations in sites.items():
        direct = set()
        for i in _returning(graphs[name]):
            if i not in evaluations:
                continue
            ev = evaluations[i]
            direct.update(ev.writes)
            for call in ev.calls:
                callee = q.callee(call)
                if callee in sites:
                    callers[callee].add(name)
                elif callee not in preserves:
                    direct.update(unknown)
        writes[name] = frozenset(direct)
    return propagate_writes(writes, callers)


def _returns(cfg, sites, writes, unknown):
    """May-write sets reaching false and true exits. Unknown results reach both."""
    gen = [0] * len(cfg.nodes)
    bits = {p: 1 << i for i, p in enumerate(unknown)}
    for i, ev in sites.items():
        gen[i] = sum(bits[p] for p in ev.modified(writes, unknown))
    _, after = flow.solve(cfg, gen, [0] * len(gen))
    masks = [0, 0]
    for i in cfg.pred[cfg.exit]:
        ret = cfg.nodes[i]
        value = ret.expr if isinstance(ret, c.Return) else None
        if isinstance(value, c.Constant) and value.type == "int" and value.value in ("0", "1"):
            masks[int(value.value)] |= after[i]
        else:
            masks[0] |= after[i]
            masks[1] |= after[i]
    return tuple(frozenset(p for p in bits if bits[p] & mask) for mask in masks)


def analyze(functions, pairs, fields, preserves, noreturn):
    """Split direct condition edges so the must solver sees outcome-specific kills."""
    unknown = frozenset(pairs)
    regions = {name: set() for name in fields}
    for pair in pairs:
        regions.setdefault(pair[0], set()).add(pair)
    graphs, sites, branches = {}, {}, {}
    for name, fn in functions.items():
        cfg = graphs[name] = flow.build(fn.body, noreturn=lambda x: q.callee(x) in noreturn)
        conditions = {x.cond for x in q.walk(fn.body) if isinstance(x, (c.If, *q.LOOPS))}
        sites[name] = {}
        for i, node in enumerate(cfg.nodes):
            if node is None:
                continue
            ev = sites[name][i] = _evaluate(node, regions, unknown)
            if (
                node in conditions
                and isinstance(node, c.FuncCall)
                and len(ev.calls) == 1
                and not ev.writes
                and q.callee(node) in functions
            ):
                branches[name, i] = [cfg.add(None, [s]) for s in cfg.succ[i]]
                cfg.succ[i] = branches[name, i]
    writes = _transitive(graphs, sites, preserves, unknown)
    results = {}
    for name, cfg in graphs.items():
        effects = {}
        for i, ev in sites[name].items():
            modified = ev.modified(writes, unknown)
            unsafe = [x for x in ev.calls if writes.get(q.callee(x), unknown)]
            targets = () if ev.writes or len(unsafe) > 1 else tuple(unsafe) or ev.calls
            if (name, i) in branches and modified:
                callee = q.callee(cfg.nodes[i])
                if callee not in results:
                    results[callee] = _returns(graphs[callee], sites[callee], writes, unknown)
                yes, no = branches[name, i]
                false, true = results[callee]
                effects[yes] = Effects(writes=true), ()
                effects[no] = Effects(writes=false), ()
                modified = frozenset()
            effects[i] = Effects(writes=modified), targets
        yield name, cfg, effects

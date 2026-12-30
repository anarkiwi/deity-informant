"""Explain unpaired word operands from the producers reaching each byte."""

from collections import defaultdict
from functools import cached_property

from pycparser import c_ast as c
from wayward_eagle.c import flow, ints, query, text

from . import cnodes as cn, lookaside, returnpairs, stateviews


def _load(expr):
    if lookaside.element(expr):
        return expr.name
    if isinstance(expr, c.StructRef) and isinstance(expr.name, c.FuncCall):
        coord = expr.name.coord
        if isinstance(coord, cn.Prov) and len(coord.halves) == 1:
            return coord.halves[0]
    if isinstance(expr, c.FuncCall) and query.callee(expr) == lookaside.DATA:
        args = query.arguments(expr)
        return args[0] if len(args) == 2 else None
    return None


def _producer(expr, globals_, names):
    if isinstance(obj := _load(expr), c.ID) and obj.name not in names:
        if isinstance(obj.coord, cn.Prov):
            accesses = [(s.pcs, s.write) for s in stateviews.origins(obj)] or [obj.coord.access]
            if any(store or None in pcs for pcs, store in accesses):
                return None
            if all(pcs for pcs, _ in accesses):
                pcs = sorted({int(pc) for sites, _ in accesses for pc in sites})
                return {"kind": "load", "object": obj.name, "pcs": pcs}
        info = globals_.get(obj.name, {})
        if info.get("object") and info.get("region") is not None:
            return {**info, "kind": "load"}
    if isinstance(expr, c.Constant) and (term := ints.literal(expr, 16)):
        return {"kind": "constant", "value": term[0]}
    if isinstance(expr, c.BinaryOp):
        if expr.op in {"+", "-", "*", "/", "%", "<<", ">>"}:
            return {"kind": "arithmetic", "operator": expr.op}
        if expr.op in {"|", "^"}:
            return {"kind": "bitwise", "operator": expr.op}
        if expr.op in ints.COMPARE:
            return {"kind": "predicate", "operator": expr.op}
        if expr.op == "&" and isinstance(expr.right, c.Constant):
            if (mask := ints.literal(expr.right, 16)) and 0 < mask[0] < 255:
                return {"kind": "mask", "mask": mask[0]}
    return None


def _kind(low, high):
    """Classify only exhaustive producer sets, independently of storage pairing."""
    a, b = ({x["kind"] for x in half} for half in (low, high))
    if not a or not b or "unresolved" in a | b:
        return "unknown"
    if a == b == {"constant"}:
        return "constant_bytes"
    if a == b == {"load"}:
        return "indexed_bytes"
    if a == b == {"state"}:
        return "state_bytes"
    if b <= {"predicate", "constant"} and "predicate" in b:
        return "selected_high"
    if a == {"constant"}:
        return "fixed_low" if len({x["value"] for x in low}) == 1 else "selected_low"
    if b == {"constant"}:
        return "fixed_high" if len({x["value"] for x in high}) == 1 else "selected_high"
    if a == {"state"} or b == {"state"}:
        return "state_low" if a == {"state"} else "state_high"
    if a == {"load"} and b == {"constant", "load"}:
        return "selected_high"
    if {"mask", "bitwise"} & (a | b):
        return "packed_bits"
    if a | b <= {"arithmetic", "constant"} and "arithmetic" in a & b:
        return "arithmetic"
    if a == {"load"} and b == {"arithmetic"}:
        operators = {x["operator"] for x in high}
        if operators == {">>"}:
            return "shifted_high"
        if operators == {"+"}:
            return "added_high"
    if any({"arithmetic", "load"} <= kinds for kinds in (a, b)):
        return "loaded_or_updated"
    return "unknown"


def _prestore(st, touched):
    """An assignment updates its destination after evaluation of a pure RHS."""
    target, rhs = cn.definition(st)
    return (
        touched == {target}
        and isinstance(st, c.Assignment)
        and not query.writes(rhs)
        and not any(query.calls(rhs))
    )


class Origins:
    """Follow unaliased local copies and internal parameters to every possible producer."""

    def __init__(self, nodes, entries, analyse, globals_=None, result_types=None):
        self.nodes = nodes
        self.entries = entries
        self.analyse = analyse
        self.globals = globals_ or {}
        self.locals = {}
        self.helpers = {
            fn.decl.name: fn
            for fn in nodes
            if isinstance(fn, c.FuncDef)
            and "static" in fn.decl.storage
            and cn.is_byte(fn.decl.type.type)
        }
        self.records = returnpairs.projections(nodes, analyse, result_types)

    @cached_property
    def _callers(self):
        callers = defaultdict(dict)
        exposed = set(self.entries)
        for fn in self.nodes:
            if not isinstance(fn, c.FuncDef):
                exposed.update(query.reads(fn))
                continue
            exposed.update(query.reads(fn.body))
            if "static" not in fn.decl.storage:
                exposed.add(fn.decl.name)
            for call in query.calls(fn.body):
                callers[query.callee(call)][fn] = None
        return {k: tuple(v) for k, v in callers.items() if k not in exposed}

    def _arguments(self, fn, name):
        """Values passed in this parameter position by every possible caller."""
        params = [p.name for p in flow.parameters(fn)]
        callee = fn.decl.name
        if name not in params or callee not in self._callers:
            yield None
            return
        pos = params.index(name)
        for caller in self._callers[callee]:
            graph, writes, _, calls = self.analyse(caller)
            for j, args in calls[callee]:
                if pos >= len(args):
                    yield None
                    return
                if touched := query.reads(args[pos]) & writes[j]:
                    target, rhs = cn.definition(graph.nodes[j])
                    if touched != {target} or not isinstance(rhs, c.FuncCall) or query.writes(rhs):
                        yield None
                        return
                yield caller, j, args[pos]

    def _definitions(self, fn, vertex, name):
        cfg, changed, _, _ = self.analyse(fn)
        todo, seen = list(cfg.pred[vertex]), set()
        while todo:
            i = todo.pop()
            if i in seen:
                continue
            seen.add(i)
            if i == cfg.entry:
                yield from self._arguments(fn, name)
            elif isinstance(cfg.nodes[i], c.FuncCall) and query.callee(cfg.nodes[i]) == "trap":
                continue
            elif name in changed[i]:
                target, value = cn.definition(cfg.nodes[i])
                yield (fn, i, value) if target == name and value is not None else None
            else:
                todo.extend(cfg.pred[i])

    def _returns(self, call):
        if not isinstance(call, c.FuncCall) or not (fn := self.helpers.get(query.callee(call))):
            return ()
        cfg = self.analyse(fn)[0]
        values = []
        for i in cfg.pred[cfg.exit]:
            st = cfg.nodes[i]
            if isinstance(st, c.FuncCall) and query.callee(st) == "trap":
                continue
            if not isinstance(st, c.Return) or st.expr is None:
                return ()
            values.append((fn, i, st.expr))
        return values

    def _trace(self, fn, vertex, expr, calls):
        todo, seen, producers = [(fn, vertex, expr)], set(), []
        while todo:
            owner, i, value = todo.pop()
            if (owner, i, value) in seen:
                continue
            seen.add((owner, i, value))
            if cn.cast_type(value) in ("uint8_t", "uint16_t"):
                todo.append((owner, i, value.expr))
                continue
            if projections := (
                self.records(owner, i, value, calls)
                if isinstance(value, c.StructRef)
                else self._returns(value)
            ):
                if isinstance(value, c.FuncCall):
                    calls.add((owner.decl.name, i, query.callee(value)))
                todo.extend(projections)
                continue
            if isinstance(value, c.TernaryOp):
                todo.extend((owner, i, arm) for arm in (value.iftrue, value.iffalse))
                continue
            if owner not in self.locals:
                names, decls = cn.local_decls(owner)
                self.locals[owner] = names, {
                    d.name for d in decls if cn.is_byte(d.type) or query.spelled(d.type, "uint16_t")
                }
            names, own = self.locals[owner]
            if isinstance(value, c.ID):
                if value.name in own:
                    sources = list(self._definitions(owner, i, value.name))
                    for source in sources:
                        if source is None:
                            continue
                        caller, j, _ = source
                        if caller != owner:
                            calls.add((caller.decl.name, j, owner.decl.name))
                        todo.append(source)
                    if sources and None not in sources:
                        continue
                    row = {"kind": "unresolved", "reason": "missing definition or untracked write"}
                elif value.name in names:
                    row = {"kind": "unresolved", "reason": "ineligible local"}
                else:
                    info = self.globals.get(value.name, {})
                    if info.get("address") is not None and "object" not in info:
                        row = {**info, "kind": "state"}
                    elif info.get("value") is not None:
                        row = {**info, "kind": "constant"}
                    else:
                        row = {"kind": "unresolved", "reason": "no storage evidence"}
            else:
                row = _producer(value, self.globals, names) or {
                    "kind": "unresolved",
                    "reason": "unsupported expression",
                }
            producers.append(dict(row, function=owner.decl.name, vertex=i, expression=text(value)))
        return sorted(producers, key=lambda x: (x["function"], x["vertex"], x["expression"]))

    def classify(self, fn, vertex, low, high):
        """A semantic kind and witnesses for both operands, or no conclusion."""
        calls = set()
        cfg, writes, _, _ = self.analyse(fn)
        changed = writes[vertex]
        a = self._trace(fn, vertex, low, calls)
        b = self._trace(fn, vertex, high, calls)
        evidence = {"low": a, "high": b, "calls": sorted(calls)}
        touched = changed & (query.reads(low) | query.reads(high))
        if touched and not (
            _prestore(cfg.nodes[vertex], touched)
            and touched <= self.globals.keys() - cn.local_decls(fn)[0].keys()
        ):
            evidence["writes_at_use"] = sorted(touched)
            return "unknown", evidence
        return _kind(a, b), evidence

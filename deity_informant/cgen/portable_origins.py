"""Follow byte producers through SSA edges, calls and returns in executable modules."""

from collections import defaultdict
import re

from . import composition, mlir, portable_pairs

_SITE = re.compile(r'^"(words|tables):(\d+)"')
_OPS = {
    "addi": "+",
    "subi": "-",
    "muli": "*",
    "shli": "<<",
    "shrui": ">>",
    "shrsi": ">>",
    "andi": "&",
    "ori": "|",
    "xori": "^",
}


def _leaf(fn, op):
    if op.name == "arith.constant":
        return {"kind": "constant", "value": op.int_prop("value") & 255}
    if op.name == "memref.load":
        base, index = op.args
        obj = fn.defs[base].prop("name")[1:]
        offset = fn.const_of(index)
        return {"kind": "load" if offset is None else "state", "object": obj, "index": offset}
    if op.name == "arith.cmpi":
        return {"kind": "predicate"}
    if op.name.startswith("arith.") and op.name[6:] in _OPS:
        symbol = _OPS[op.name[6:]]
        return {"kind": "bitwise" if symbol in "&|^" else "arithmetic", "operator": symbol}
    return {"kind": "unresolved", "operation": op.name}


def _reachable(blocks):
    """Follow only executable edges. The DI trap ABI cannot return to its caller."""
    by_name = {block.name: block for block in blocks}
    seen = set()
    todo = [blocks[0]]
    while todo:
        block = todo.pop()
        if block in seen:
            continue
        seen.add(block)
        for i, op in enumerate(block.ops):
            if op.name == "func.call" and op.prop("callee") == "@trap":
                del block.ops[i + 1 :]
                break
        todo.extend(by_name[s] for s in block.ops[-1].succs)
    return [b for b in blocks if b in seen]


def _composition(args, low, high):
    if args[0] == args[1]:
        return "repeated"
    resolved = composition.classify(low, high)
    if resolved != "unknown" or not low or not high:
        return resolved
    if any(v["kind"] == "unresolved" for half in (low, high) for v in half):
        return "unknown"
    if any(all(p["kind"] == "arithmetic" for p in half) for half in (low, high)):
        return "arithmetic"
    return "unknown"


class Origins:
    """A module-local index of entry arguments, branch arguments and return paths."""

    def __init__(self, module):
        self.funcs = {}
        self.calls = defaultdict(list)
        self.returns = defaultdict(list)
        self.views = []
        self.private = set()
        for op in mlir.parse(module).regions[0][0].ops:
            if op.name != "func.func" or not op.regions[0][0].ops:
                continue
            name = op.prop("sym_name")
            if op.prop("sym_visibility") == "private":
                self.private.add(name)
            f = self.funcs[name] = mlir.Values(_reachable(op.regions[0]))
            for inst in f.walk():
                if inst.name == "func.call":
                    self.calls[inst.prop("callee")[1:]].append((name, inst))
                    if site := _SITE.match(inst.where):
                        self.views.append((site[1], int(site[2]), name, inst))
                elif inst.name == "func.return":
                    self.returns[name].append(inst)

        self.params = {
            (name, v): i
            for name, fn in self.funcs.items()
            for i, (v, _) in enumerate(fn.blocks[0].args)
        }
        roots = {(name, v) for kind, _, name, op in self.views if kind == "words" for v in op.args}
        self.summaries = self._solve(roots)

    def _transfer(self, key, read):
        name, value = key
        fn = self.funcs[name]
        if value in fn.arg_src:
            for op, i, _ in fn.arg_src[value]:
                yield from read((name, op.args[i]))
            return
        op = fn.defs.get(value)
        if op is not None:
            if op.name == "func.call" and (target := op.prop("callee")[1:]) in self.funcs:
                for ret in self.returns[target]:
                    column = ret.args[op.res.index(value)]
                    for origin in read((target, column)):
                        if origin in self.params:
                            yield from read((name, op.args[self.params[origin]]))
                        else:
                            yield origin
                return
            if op.name in ("arith.trunci", "arith.extui", "arith.extsi", "arith.select"):
                for v in op.args[int(op.name == "arith.select") :]:
                    yield from read((name, v))
                return
        yield key

    def _solve(self, roots):
        """Least fixed point over demanded results, substituting formals at the exact call."""
        pending = set(roots)
        summaries = {}
        users = defaultdict(set)

        def read(dep):
            users[dep].add(current)
            if dep not in summaries:
                pending.add(dep)
            return summaries.get(dep, ())

        while pending:
            current = pending.pop()
            dest = summaries.setdefault(current, set())
            delta = set(self._transfer(current, read)) - dest
            if not delta:
                continue
            dest.update(delta)
            pending.update(users[current])
            for origin in delta:
                if origin in self.params:
                    pending.update(
                        (caller, call.args[self.params[origin]])
                        for caller, call in self.calls[origin[0]]
                        if (caller, call.args[self.params[origin]]) not in summaries
                    )
        return summaries

    def producers(self, name, value):
        """Resolve open formal parameters over all callers of the containing definition."""
        pending = [(name, value)]
        visited = set()
        leaves = set()
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            for origin in self.summaries[key]:
                if origin in self.params and origin[0] in self.private and self.calls[origin[0]]:
                    pending.extend(
                        (caller, call.args[self.params[origin]])
                        for caller, call in self.calls[origin[0]]
                    )
                else:
                    leaves.add(origin)
        for owner, v in sorted(leaves):
            fn = self.funcs[owner]
            op = fn.defs.get(v)
            if op is None:
                yield {"kind": "unresolved", "argument": (owner, v)}
            else:
                yield _leaf(fn, op)

    def report(self):
        """Index words and indexed memory operations by their source location identities."""
        rows = {"words": {}, "tables": {}}
        for kind, identity, name, op in self.views:
            if kind == "words":
                low, high = (list(self.producers(name, v)) for v in op.args)
                label = _composition(op.args, low, high)
                row = {"composition": label, "low": low, "high": high}
                row["sources"] = portable_pairs.sources(self, name, *op.args)
            else:
                target = self.funcs[op.prop("callee")[1:]]
                (access,) = (o for o in target.walk() if o.name in ("memref.load", "memref.store"))
                row = {
                    "object": target.defs[access.args[-2]].prop("name")[1:],
                    "write": access.name == "memref.store",
                }
            rows[kind][identity] = row
        return rows


def compare(semantic, module, storage):
    """Audit producer evidence and logical storage against the checkpoint's uses."""
    report = Origins(module).report()
    unknown, unpaired = [], []
    for i, row in enumerate(semantic["words"]):
        actual = report["words"].get(row.get("view_id"), {})
        if actual.get("composition", "unknown") == "unknown":
            unknown.append(i)
        if row["composition"] == "paired" and not actual.get("sources"):
            unpaired.append(i)
    missing, changed, roles = [], [], []
    for i, row in enumerate(semantic["tables"]):
        identity = row.get("view_id")
        if identity not in report["tables"]:
            missing.append(i)
        if "storage" not in row:
            continue
        expected = row["storage"]
        found = storage.get(str(identity), {})
        if expected.get("kind") != found.get("kind"):
            roles.append(i)
        if expected.keys() - {"name", "kind"} != found.keys() - {"name", "kind"} or any(
            found.get(k) != v for k, v in expected.items() if k not in ("name", "kind")
        ):
            changed.append(i)
    return {
        "unknown_words": unknown,
        "unpaired_words": unpaired,
        "missing_accesses": missing,
        "storage_changes": changed,
        "role_changes": roles,
    }

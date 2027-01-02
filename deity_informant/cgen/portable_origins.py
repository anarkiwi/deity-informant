"""Follow byte producers through SSA edges, calls and returns in executable modules."""

from deity_informant_emitc import locations as locs
from . import composition, mlir, portable_pairs, provenance

_VIEWS = ("words", "tables")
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


class Origins(provenance.Provenance):
    """A module-local index of entry arguments, branch arguments and return paths."""

    def __init__(self, module):
        super().__init__()
        self.views = []
        self.private = set()
        for op in mlir.parse(module).regions[0][0].ops:
            if op.name != "func.func" or not op.regions[0] or not op.regions[0][0].ops:
                continue
            name = op.prop("sym_name")
            if op.prop("sym_visibility") == "private":
                self.private.add(name)
            self.index(name, op.regions[0])
            for inst in self.funcs[name].walk():
                kind = location.kind if (location := locs.decode(inst.where)) else ""
                if inst.name in ("func.call", "memref.load", "memref.store") and kind in _VIEWS:
                    self.views.append((kind, locs.numbered(inst.where, kind), name, inst))

        self.tables = {
            op: self._table(name, op) for kind, _, name, op in self.views if kind == "tables"
        }

    def follow(self, name):
        return name in self.private

    def _local(self, name, value, role, symbolic, link):
        op = self.funcs[name].defining(
            value, "arith.trunci", "arith.extui", "arith.extsi", "arith.select"
        )
        if not op:
            return (name, value), role
        for arg in op.args[int(op.name == "arith.select") :]:
            link((name, arg, role, symbolic))
        return None

    def producers(self, name, value):
        """Preserve argument identities and deterministic producer order."""
        for (owner, v), _ in sorted(self.trace(name, value)):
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
                row = self.tables[op].copy()
            rows[kind][identity] = row
        return rows

    def _table(self, name, op):
        """Identify a physical access or a read replaced by a constant byte."""
        target = self.funcs[name]
        if op.name == "func.call":
            callee = op.prop("callee")[1:]
            target = self.funcs[callee]
            body = list(target.walk())
            if callee in self.private and len(target.blocks) == 1 and len(body) == 2:
                value, ret = body
                if (
                    value.name == "arith.constant"
                    and tuple(value.types[1]) == ("i8",)
                    and ret.name == "func.return"
                    and ret.args == value.res
                ):
                    return {
                        "kind": "folded",
                        "value": value.int_prop("value") & 255,
                        "write": False,
                    }
            accesses = [o for o in body if o.name in ("memref.load", "memref.store")]
            if len(accesses) != 1:
                raise ValueError(f"expected one table access in {callee}, got {len(accesses)}")
            op = accesses[0]
        return {
            "object": target.defs[op.args[-2]].prop("name")[1:],
            "write": op.name == "memref.store",
        }

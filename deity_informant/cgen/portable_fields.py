"""Finite equality saturation over bit projections of pure MLIR integer values."""

from networkx.utils import UnionFind

from . import mlir


def _identity(op, a, b):
    """Reduce a Boolean operation modulo commutativity and known equalities."""
    if op == "arith.andi":
        if 0 in (a, b):
            return 0
        if a == b or 1 in (a, b):
            return b if a == 1 else a
    elif op == "arith.ori" and 1 in (a, b):
        return 1
    elif a == b:
        return 0 if op == "arith.xori" else a
    elif 0 in (a, b):
        return b if a == 0 else a
    return None


def _saturate(classes, equations):
    """Close Boolean identities and congruences. Each change merges two classes."""
    remaining = len(classes.parents) + 3 * len(equations) + 1
    changed = True
    while changed:
        changed = False
        terms = {}
        for result, op, left, right in equations:
            a, b = classes[left], classes[right]
            atoms = {classes[0]: 0, classes[1]: 1}
            equal = _identity(op, atoms.get(a, a), atoms.get(b, b))
            if equal is None:
                equal = terms.setdefault((op, frozenset((a, b))), result)
            if classes[result] != classes[equal]:
                remaining -= 1
                if remaining < 0:
                    raise RuntimeError(f"bit equality did not settle at {op} {result}")
                classes.union(result, equal)
                changed = True


def _classes(f, roots):
    """Leave loads, block arguments and non-bitwise operations as distinct atoms."""
    classes, equations, seen = UnionFind(), [], {}
    pending = list(roots)
    while pending:
        v = pending.pop()
        if v in seen:
            continue
        seen[v] = None
        op = f.defs.get(v)
        if not op or any(f.types[x] not in ("i1", "i8", "i16") for x in op.args):
            continue
        bits = range(f.width(v))
        if (literal := f.const_of(v)) is not None:
            for i in bits:
                classes.union((v, i), (literal >> i) & 1)
            continue
        if op.name in ("arith.andi", "arith.ori", "arith.xori"):
            a, b = op.args
            pending.extend((a, b))
            equations.extend(((v, i), op.name, (a, i), (b, i)) for i in bits)
            continue
        if op.name in ("arith.shrui", "arith.shli"):
            shift = f.const_of(op.args[1])
            if shift is None or shift not in bits:
                continue
            if op.name == "arith.shli":
                shift = -shift
        elif op.name in ("arith.trunci", "arith.extui"):
            shift = 0
        else:
            continue
        src = op.args[0]
        pending.append(src)
        for i in bits:
            classes.union((v, i), (src, i + shift) if 0 <= i + shift < f.width(src) else 0)
    _saturate(classes, equations)
    return classes, [v for v in seen if f.types[v] == "i16"]


class Builder:
    """Build a straight-line sequence with fresh names in the caller's namespace."""

    def __init__(self, f, block):
        self.f, self.block = f, block
        self.ops = []

    def emit(self, name, *args, typ="i16", props=""):
        types = self.f.types
        v = f"%field{len(types)}"
        while v in types:
            v += "_"
        types[v] = typ
        self.ops.append(
            mlir.Op(
                name if name == "func.call" else "arith." + name,
                [v],
                list(args),
                props,
                [],
                ([types[a] for a in args], [typ]),
                parent=self.block,
            )
        )
        return v

    def literal(self, n, typ="i16"):
        return self.emit("constant", typ=typ, props=f"value = {n} : {typ}")

    def word(self, low, high, part, join):
        """Extract the cheapest exact word, preserving even unused bus bits."""
        eq, words = _classes(self.f, (low, high))
        split = part.shift
        if any(eq[low, i] != eq[0] for i in range(split, 8)):
            return None
        target = [eq[low, i] for i in range(split)] + [eq[high, i] for i in range(8)]
        masked = None
        for v in words:
            bits = [eq[v, i] for i in range(len(target))]
            if bits == target:
                return v
            if bits[: part.width] + [eq[0]] * (len(bits) - part.width) == target:
                masked = v
        if masked:
            return self.emit("andi", masked, self.literal((1 << part.width) - 1))
        a, b = self.f.const_of(low), self.f.const_of(high)
        if a is not None and b is not None:
            return self.literal((a & 255) | ((b & 255) << split))
        if low == high or any(
            v in self.f.defs and not self.f.defining(v, "memref.load", "arith.constant")
            for v in (low, high)
        ):
            return None
        if split == 8 and join:
            return self.emit("func.call", low, high, props=f"callee = @{join}")
        lo, hi = self.emit("extui", low), self.emit("extui", high)
        return self.emit("ori", self.emit("shli", hi, self.literal(split)), lo)

    def lanes(self, word, split):
        low = self.emit("trunci", word, typ="i8")
        if split < 8:
            low = self.emit("andi", low, self.literal((1 << split) - 1, "i8"), typ="i8")
        high = self.emit("shrui", word, self.literal(split))
        return low, self.emit("trunci", high, typ="i8")

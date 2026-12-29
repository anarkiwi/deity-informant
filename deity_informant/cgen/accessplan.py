"""Bind residual region accesses to supported lvalues over the existing storage."""

from collections import Counter, defaultdict
from dataclasses import replace

from pycparser import c_ast as c
from wayward_eagle.c import query
from wayward_eagle.c.ints import literal

from . import cnodes as cn, lookaside


def roles(updates):
    """Collect roles per byte, retaining conflicts between interpretations."""
    found = defaultdict(set)
    for group in ("cells", "words", "elements"):
        for address, row in updates[group].items():
            found[int(address)].add(row["role"])
            if "high" in row:
                found[row["high"]].add(row["role"])
    for address, row in updates["accesses"].items():
        found[int(address)].add(row["role"])
    return {a: next(iter(r)) for a, r in found.items() if len(r) == 1}


def _target(mod, base, sub, span, known, word):
    """A fixed location or a single role across all certified data-slot targets."""
    origin, size = span
    if isinstance(sub, c.Constant) and (value := literal(sub, 16)):
        offset = value[0]
        targets = {origin + offset}
        if word:
            targets.add(origin + offset + 1)
        indexed = word
    else:
        at = base.coord
        if word or not isinstance(at, cn.Prov) or not at.access[0] or at.also:
            return None
        pcs, write = at.access
        targets = set()
        for pc in pcs:
            if pc is None or not (seen := mod.own_accesses(pc, write)):
                return None
            targets.update(seen)
        indexed = True
    first, last = min(targets), max(targets)
    if first < origin or last >= origin + size:
        return None
    role = known.get(first)
    if not role or any(known.get(a) != role for a in targets):
        return None
    if indexed and all(known.get(a) == role for a in range(origin, first)):
        first = origin
    return role, first - origin, indexed


def _index(sub, offset):
    if not offset:
        return sub
    if isinstance(sub, c.Constant):
        return cn.const(literal(sub, 16)[0] - offset)
    if isinstance(sub, c.BinaryOp) and sub.op == "+":
        if cn.key(sub.left) == cn.key(cn.const(offset)):
            return sub.right
        if (
            isinstance(sub.left, c.BinaryOp)
            and sub.left.op == "+"
            and cn.key(sub.left.left) == cn.key(cn.const(offset))
        ):
            return c.BinaryOp("+", sub.left.right, sub.right, sub.coord)
    return c.BinaryOp("-", sub, cn.const(offset))


def _apply(node, name, alias, word):
    """Keep original subscript evaluation and access markers."""
    if word:
        low, high = cn.prov(node).halves
        base = c.ID(name, low.coord)
        result = cn.call(lookaside.NEXT, base, _index(node.args.exprs[1], alias["offset"]))
        result.coord = replace(node.coord, halves=(base, c.ID(name, high.coord)))
        return result
    if not alias["indexed"]:
        base = c.ID(name)
        at = cn.prov(node.name)
        base.coord = replace(cn.prov(node), alias=True, access=at.access, also=at.also)
        return base
    return c.ArrayRef(
        c.ID(name, node.name.coord), _index(node.subscript, alias["offset"]), node.coord
    )


def _parts(node):
    if isinstance(node, c.ArrayRef):
        return node.name, node.subscript, False
    if (
        isinstance(node, c.FuncCall)
        and getattr(node.name, "name", None) == lookaside.NEXT
        and isinstance(node.coord, cn.Prov)
        and len(node.coord.halves) == 2
    ):
        return *node.args.exprs, True
    return None


def bind(mod, functions):
    """Allocate one logical view per role, storage origin and access form."""
    if mod.proof is None or not mod.uses.regions:
        return
    known = roles(mod.transitions | {"accesses": mod.access_roles})
    spans = {f"R{k}": mod.mem.regions[k] for k in mod.uses.regions}
    names = {}
    counts = Counter()
    reserved = {
        n.name for fn in functions for n in cn.walk(fn) if isinstance(n, c.Decl)
    } | mod.hw_names.keys()

    def rewrite(node):
        parts = _parts(node)
        if not parts or not isinstance(parts[0], c.ID):
            return None
        base, sub, word = parts
        region = base.name
        if region not in spans:
            return None
        target = _target(mod, base, sub, spans[region], known, word)
        if target is None:
            return None
        role, offset, indexed = target
        key = (region, target)
        if key not in names:
            stem = role + ("_span" if indexed else "_cell")
            while f"{stem}{counts[stem]}" in reserved:
                counts[stem] += 1
            name = names[key] = f"{stem}{counts[stem]}"
            counts[stem] += 1
            mod.access_aliases[name] = {
                "region": region,
                "address": int(spans[region][0] + offset),
                "offset": int(offset),
                "role": role,
                "indexed": indexed,
            }
        name = names[key]
        result = _apply(node, name, mod.access_aliases[name], word)
        if indexed and not word:
            result.subscript = query.replaced(result.subscript, rewrite)
        return result

    for fn in functions:
        if isinstance(fn, c.FuncDef):
            fn.body = query.replaced(fn.body, rewrite)


def definitions(aliases):
    """Scalar macros expand to lvalues. Spans share their region's element type."""
    for name, alias in aliases.items():
        base, offset = alias["region"], alias["offset"]
        expr = f"{base} + {offset}" if alias["indexed"] else f"{base}[{offset}]"
        yield f"#define {name} ({expr})"


def verify(checkpoint, objects):
    """Check every emitted alias against the planned byte, type and region."""
    aliases = checkpoint.get("aliases", {})
    if not aliases:
        return
    known = roles(checkpoint["updates"])
    emitted = set()
    for use in checkpoint["region_uses"]:
        if use["raw"]:
            continue
        name = use["name"]
        if name not in aliases or not aliases[name].items() <= use.items():
            raise ValueError("unplanned region alias")
        emitted.add(name)
    if emitted != aliases.keys():
        raise ValueError("unemitted region alias")
    for alias in aliases.values():
        region = objects.get(alias["region"])
        address = alias["address"]
        if (
            not region
            or region["kind"] != "region"
            or not 0 <= alias["offset"] < region["bytes"]
            or region["address"] + alias["offset"] != address
            or known.get(address) != alias["role"]
        ):
            raise ValueError("invalid region alias")

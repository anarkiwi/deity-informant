"""Bind residual region accesses to supported lvalues over the existing storage."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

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


@dataclass(frozen=True, slots=True)
class View:
    """A logical interpretation and its placement within a physical region."""

    role: str
    offset: int
    indexed: bool
    basis: str
    witness: int | None = field(default=None, compare=False)


def _parts(node):
    """Normalize each typed memory expression to its bases, index and addressing mode."""
    if isinstance(node, c.ArrayRef) and isinstance(node.name, c.ID):
        return (node.name,), node.subscript, None
    if isinstance(node, c.FuncCall) and isinstance(node.coord, cn.Prov):
        mode = getattr(node.name, "name", None)
        if mode in (lookaside.DATA, lookaside.NEXT) and node.coord.halves:
            return node.coord.halves, node.args.exprs[1], mode
    return None


def _origins(bases):
    for base in bases:
        at = cn.prov(base)
        if at.origin:
            yield at.origin
        yield from at.companions


def _targets(parts, origin):
    bases, sub, mode = parts
    if mode != lookaside.DATA and isinstance(sub, c.Constant) and (value := literal(sub, 16)):
        return set(range(origin + value[0], origin + value[0] + len(bases)))
    targets = set()
    for base in bases:
        at = cn.prov(base)
        if not at.origin:
            return set()
        for source in (at.origin, *at.companions):
            if source.targets:
                targets.update(source.targets)
            elif source.interval[0] == source.interval[1]:
                targets.add(source.interval[0])
            else:
                return set()
    return targets


def _operation_role(evidence):
    """The operation's dataflow can disambiguate bytes shared across functions."""
    return "_".join(sorted(set(evidence) - {""}))


def _absolute(parts):
    """An address is already relative to a relocatable region's own origin."""
    bases, sub, mode = parts
    return mode == lookaside.DATA or (
        isinstance(sub, c.BinaryOp)
        and sub.op == "-"
        and isinstance(sub.right, c.ID)
        and sub.right.name == bases[0].name + "_ORG"
    )


def _target(parts, span, known):
    origin, size = span
    bases, sub, mode = parts
    indexed = bool(mode) or not isinstance(sub, c.Constant)
    targets = _targets(parts, origin)
    if targets and (min(targets) < origin or max(targets) >= origin + size):
        return "outside_region"
    first = min(targets, default=origin)
    role = known.get(first)
    if targets and role and all(known.get(a) == role for a in targets):
        offset = first - origin
        if indexed and (
            _absolute(parts)
            or any(o.interval[0] < first for o in _origins(bases))
            or all(known.get(a) == role for a in range(origin, first))
        ):
            offset = 0
        return View(role, offset, indexed, "storage", first)
    local = _operation_role(o.role for o in _origins(bases))
    if local:
        return View(local, 0 if indexed else first - origin, indexed, "operation")
    if not targets:
        return "missing_targets"
    return "mixed_roles" if any(a in known for a in targets) else "missing_role"


def relative(sub, offset, *, modular=False):
    """The byte index of an expression relative to a view origin."""
    if not offset:
        return sub
    if isinstance(sub, c.Constant):
        return cn.const(literal(sub, 16)[0] - offset)
    if isinstance(sub, c.BinaryOp) and sub.op == "+":
        if cn.key(sub.left) == cn.key(cn.const(offset)):
            return sub.right
        if modular and isinstance(sub.left, c.Constant) and (value := literal(sub.left, 16)):
            delta = value[0] - offset
            if not delta:
                return sub.right
            return c.BinaryOp("+" if delta > 0 else "-", sub.right, cn.const(abs(delta), True))
        if (
            isinstance(sub.left, c.BinaryOp)
            and sub.left.op == "+"
            and cn.key(sub.left.left) == cn.key(cn.const(offset))
        ):
            return c.BinaryOp("+", sub.left.right, sub.right, sub.coord)
    return c.BinaryOp("-", sub, cn.const(offset))


def _apply(node, parts, name, alias, rewrite):
    """Retain access markers and evaluation order through nested addresses."""
    bases, sub, mode = parts
    base = c.ID(name, bases[0].coord)
    if not alias["indexed"]:
        at = cn.prov(base)
        base.coord = replace(
            cn.prov(node),
            alias=True,
            access=at.access,
            also=at.also,
            origin=at.origin,
            companions=at.companions,
        )
        return base
    index = query.replaced(sub, rewrite)
    if mode != lookaside.DATA:
        if _absolute(parts):
            index = c.BinaryOp("-", index.left, c.ID(name + "_ORG", index.right.coord), index.coord)
        else:
            index = relative(index, alias["offset"])
    if mode:
        result = cn.call(mode, base, index)
        halves = (base, *(c.ID(name, high.coord) for high in bases[1:]))
        result.coord = replace(node.coord, halves=halves)
        return result
    return c.ArrayRef(base, index, node.coord)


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
        if not parts:
            return None
        base = parts[0][0]
        region = base.name
        if region not in spans:
            return None
        target = _target(parts, spans[region], known)
        if isinstance(target, str):
            cn.prov(base).rejection = target
            return None
        key = (region, target)
        if key not in names:
            stem = target.role + ("_span" if target.indexed else "_cell")
            while f"{stem}{counts[stem]}" in reserved:
                counts[stem] += 1
            name = names[key] = f"{stem}{counts[stem]}"
            counts[stem] += 1
            mod.access_aliases[name] = {
                "region": region,
                "address": int(spans[region][0] + target.offset),
                "offset": int(target.offset),
                "role": target.role,
                "indexed": target.indexed,
                "basis": target.basis,
                "witness": None if target.witness is None else int(target.witness),
            }
        name = names[key]
        if _absolute(parts):
            mod.access_aliases[name]["absolute"] = True
        return _apply(node, parts, name, mod.access_aliases[name], rewrite)

    for fn in functions:
        if isinstance(fn, c.FuncDef):
            fn.body = query.replaced(fn.body, rewrite)


def definitions(aliases):
    """Scalar macros expand to lvalues. Spans share their region's element type."""
    for name, alias in aliases.items():
        base, offset = alias["region"], alias["offset"]
        expr = f"{base}[{offset}]"
        if alias["indexed"]:
            expr = f"{base} + {offset}" if offset else base
        yield f"#define {name} ({expr})"
        if alias.get("absolute"):
            yield f"#define {name}_ORG {base}_ORG"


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
        if aliases[name].get("basis") == "operation":
            role = _operation_role(o["role"] for o in use.get("origins", []))
            if not role or role != aliases[name]["role"]:
                raise ValueError("unsupported operation role")
        emitted.add(name)
    if emitted != aliases.keys():
        raise ValueError("unemitted region alias")
    for alias in aliases.values():
        region = objects.get(alias["region"])
        address = alias["address"]
        witness = alias.get("witness", address)
        if (
            not region
            or region["kind"] != "region"
            or not 0 <= alias["offset"] < region["bytes"]
            or region["address"] + alias["offset"] != address
        ):
            raise ValueError("invalid region alias")
        if alias.get("absolute") and (alias["offset"] or not alias["indexed"]):
            raise ValueError("invalid address origin")
        if alias.get("basis") != "operation" and (
            known.get(witness) != alias["role"]
            or not address <= witness < region["address"] + region["bytes"]
        ):
            raise ValueError("invalid region role")

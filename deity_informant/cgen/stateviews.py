"""Logical arrays and pointer bytes within shared physical storage."""

from collections import defaultdict

from pycparser import c_ast as c
from wayward_eagle.c import query

from . import cnodes as cn, lookaside


def region(obj, aliases):
    """Backing allocation shared by absolute and relative views."""
    return aliases.get(obj.name, {}).get("region", obj.name)


def origins(obj):
    """Every original access represented by a byte expression."""
    at = obj.coord
    if isinstance(at, cn.Prov) and at.origin:
        return (at.origin, *at.companions)
    return ()


def _pointer(expr, slot, aliases, spans):
    if lookaside.element(expr):
        obj = expr.name
    elif isinstance(expr, c.FuncCall) and query.callee(expr) == lookaside.DATA:
        obj = query.arguments(expr)[0]
    else:
        return None
    evidence = origins(obj)
    if len(evidence) != 1:
        return None
    (at,) = evidence
    if at.write or not at.pcs or None in at.pcs or at.slot != slot or len(at.targets) != 1:
        return None
    name = region(obj, aliases)
    (addr,) = at.targets
    if name in spans and spans[name][0] <= addr < spans[name][1]:
        return name, addr, at.pcs
    return None


def pointer(low, high, aliases, spans):
    """Match adjacent certified pointer slots of the same instruction."""
    a = _pointer(low, "pointer_low", aliases, spans)
    if a is None:
        return None
    name, addr, pcs = a
    if _pointer(high, "pointer_high", aliases, spans) == (name, addr + 1, pcs):
        offset = addr - spans[name][0]
        return f"{name}[{offset}]", f"{name}[{offset + 1}]"
    return None


def arrays(candidates, aliases, spans, excluded=None):
    """Group certified accesses by backing and fixed base, retaining sparse lookup indices."""
    groups = defaultdict(list)
    for obj, (base, _), _ in candidates:
        groups[region(obj, aliases), base].append(obj)
    owners, conflicts, result = {}, set(), {}
    for (name, base), objects in groups.items():
        accesses = [origins(obj) for obj in objects]
        evidence = [at for site in accesses for at in site]
        targets = frozenset().union(*(at.targets for at in evidence))
        for address in targets:
            other = owners.setdefault((name, address), base)
            if base != other:
                conflicts.update(((name, other), (name, base)))
        if not all(accesses) or not all(at.targets and at.slot == "data" for at in evidence):
            continue
        if len(targets) < 2:
            continue
        start, stop = min(targets), max(targets) + 1
        if start < max(base, spans[name][0]) or stop > min(spans[name][1], base + 256):
            continue
        modes = {at.write for at in evidence}
        sparse = stop - start != len(targets)
        if modes == {False}:
            if excluded is None or not targets.isdisjoint(excluded):
                continue
        elif sparse or modes == {True}:
            continue
        storage = {
            "region": name,
            "offset": start - spans[name][0],
            "first_index": start - base,
            "length": stop - start,
        }
        if modes == {False}:
            storage["kind"] = "lookup"
            if sparse:
                storage["indices"] = sorted(address - base for address in targets)
        result[name, base] = storage
    return {
        obj: storage
        for key, storage in result.items()
        if key not in conflicts
        for obj in groups[key]
    }


def word_roles(mod):
    """Distinguish held word tables from positions advanced by the play loop."""
    views = {name: (addr, key) for addr, (name, key, _) in mod.dobjs.items()}
    roles = {}
    for low, high in mod.words.items():
        if low not in views or high not in views:
            continue
        (a, x), (b, y) = views[low], views[high]
        word = low.removesuffix(lookaside.HALVES[0])
        if all(isinstance(k, tuple) and k[0] == "held" for k in (x, y)):
            roles[word] = "table"
        else:
            cell = mod.element_cells.get(a, mod.calls_do.get(a))
            if cell and cell.word == (a, b) and cell.role == "cursor":
                roles[word] = "cursor"
    return roles


def positioned(expr, roles):
    """Ordered table and cursor sources of an additive word address."""
    if expr.op != "+":
        return None
    sources = {}
    for term in (expr.left, expr.right):
        if not isinstance(term, c.FuncCall) or query.callee(term) != lookaside.READ:
            return None
        name = query.arguments(term)[0].name
        sources[roles.get(name)] = name
    if "table" in sources and "cursor" in sources:
        return sources["table"], sources["cursor"]
    return None

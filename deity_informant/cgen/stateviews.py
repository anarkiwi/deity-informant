"""Logical arrays and pointer bytes within shared physical storage."""

from collections import defaultdict

from networkx.utils import UnionFind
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


def _witnessed(module, evidence):
    """Verify each view against the instruction's independent bus targets."""
    for at in evidence:
        if not at.pcs or None in at.pcs:
            return False
        targets = [module.own_accesses(pc, at.write) for pc in at.pcs]
        if not all(targets) or frozenset().union(*targets) != at.targets:
            return False
    return True


def footprint(name, start, first, stop, targets, base):
    """Describe a physical span and any sparse offsets in the accessor's coordinates."""
    storage = {"region": name, "offset": int(first - start), "length": int(stop - first)}
    if stop - first != len(targets):
        storage["indices"] = sorted(int(address - base) for address in targets)
    return storage


def _descriptor(name, base, targets, span):
    start, stop = min(targets), max(targets) + 1
    if start < max(base, span[0]) or stop > min(span[1], base + 256):
        return None
    storage = footprint(name, span[0], start, stop, targets, base)
    storage["first_index"] = int(start - base)
    return storage


def arrays(candidates, aliases, spans, excluded=None, module=None):
    """Group intersecting fixed views by their exact physical addresses."""
    groups = defaultdict(list)
    for obj, (base, _), _ in candidates:
        groups[region(obj, aliases), base].append(obj)
    return storage_views(groups, spans, excluded, module, origins)


def storage_views(groups, spans, excluded, module, evidence_of):
    """Resolve named address groups from bus evidence, before or after C lowering."""
    owners, views, result = {}, {}, {}
    components = UnionFind(groups)
    for key, objects in groups.items():
        name, base = key
        accesses = [evidence_of(obj) for obj in objects]
        evidence = [at for site in accesses for at in site]
        targets = frozenset().union(*(at.targets for at in evidence))
        for address in targets:
            other = owners.setdefault((name, address), key)
            if key != other:
                components.union(key, other)
        if not all(accesses) or not all(at.targets and at.slot == "data" for at in evidence):
            continue
        if storage := _descriptor(name, base, targets, spans[name]):
            views[key] = storage, targets, evidence
    for keys in components.to_sets():
        if not keys <= views.keys():
            continue
        shared = len(keys) > 1

        def verified(key):
            _, targets, evidence = views[key]
            return (
                module is not None
                and module.proof is not None
                and not any(module.mem.vol[a] for a in targets)
                and _witnessed(module, evidence)
            )

        if shared and not all(map(verified, keys)):
            continue
        offset = min(views[key][0]["offset"] for key in keys)
        for key in keys:
            storage, targets, evidence = views[key]
            modes = {at.write for at in evidence}
            readonly = excluded is not None and targets.isdisjoint(excluded)
            if shared:
                storage.update(
                    kind="shared",
                    shared_offset=offset,
                    base_offsets=sorted(int(b - spans[r][0]) for r, b in keys),
                )
            elif len(targets) > 1 and modes == {False} and readonly:
                storage["kind"] = "lookup"
            elif len(targets) > 1 and modes == {True, False} and "indices" not in storage:
                storage["kind"] = "state"
            elif not verified(key):
                continue
            elif modes == {True}:
                storage["kind"] = "store"
            elif modes == {True, False}:
                storage["kind"] = "state"
            elif len(targets) == 1 and readonly:
                storage["kind"] = "cell"
            else:
                continue
            for obj in groups[key]:
                result[obj] = storage
    return result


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

"""Select compatible roles for overlapping indexed views before emission."""

from collections import defaultdict
from contextvars import ContextVar

from networkx.utils import UnionFind

from . import packing, patterns, playloop, viewplan

enabled = ContextVar("representation_rules", default=None)


def shared_storage(mod, writable):
    """Retain contiguous live bytes together while allowing independent scalar views."""
    if mod.storage_policy == "shared" or not writable:
        return writable
    if mod.storage_policy == "separate":
        return set()
    touched = {a for targets in mod.proof.accesses.values() for a in targets}
    for lo, hi in mod.mem.written:
        touched.update(range(lo, hi))
    return {a for a in writable if a - 1 in touched or a + 1 in touched}


def allowed(rule):
    """Development studies can remove constructors, never add unsupported ones."""
    rules = enabled.get()
    return rules is None or rule in rules or rule == "fallback"


def state(mod):
    """Freeze carried updates once for representation selection and reporting."""
    mod.transitions = playloop.info(
        mod.calls_do, mod.elements_do, extra=mod.scalar_roles, fields=mod.field_roles
    )
    mod.recurrences = patterns.recover(mod.transitions) if allowed("recurrence") else {}


def role(mod, address, *, field=False):
    """Select a carried update before considering an access-only classification."""
    if address in mod.recurrences:
        return mod.recurrences[address].kind
    cell = mod.calls_do.get(address)
    if field:
        cell = mod.element_cells.get(address, cell)
    roles = mod.field_roles if field else mod.scalar_roles
    return cell.role if cell else roles.get(address, {}).get("role")


def _groups(plans):
    """Unify views sharing a byte or a copied source effect."""
    groups = UnionFind(plans)
    owners = {}
    for a, plan in plans.items():
        for target in plan["targets"]:
            groups.union(a, owners.setdefault(target, a))
        for store in plan["stores"]:
            for pc in store.pcs:
                groups.union(a, owners.setdefault(("write", pc), a))
    return groups.to_sets()


def _resolve(plans, group):
    """Prefer a common interpretation. Preserve site-scoped roles on disagreement."""
    names = set.intersection(
        *(
            {n for k, n in plans[a]["choices"].items() if allowed(k) and k != "fallback"}
            for a in group
        )
    )
    ranks = defaultdict(int)
    for a in group:
        for rank, name in enumerate(plans[a]["choices"].values()):
            if name in names:
                ranks[name] += rank
    shared = min(names, key=lambda n: (ranks[n], n), default=None)
    root = min(group)
    for a in group:
        plan = plans[a]
        choices = plan["choices"]
        rule = next(k for k, n in choices.items() if allowed(k) and (shared is None or n == shared))
        plan.update(rule=rule, component=root, scope="shared" if shared else "local")
        if rule == "fallback" and not plan["reason"]:
            plan["reason"] = "no enabled constructor"


def single(mod, anchor):
    """Resolve a field or a held origin with no indexed stores."""
    plans = {anchor: viewplan.options(mod, anchor)}
    _resolve(plans, {anchor})
    return plans[anchor]


def select(mod):
    """Resolve the complete store graph before any view consumes a name."""
    plans = {a: viewplan.options(mod, a) for a in sorted(mod.store_anchors)}
    for group in _groups(plans):
        _resolve(plans, group)
    return plans


def verify(plans):
    """Recheck compatibility and update witnesses without consulting the selector."""
    for group in _groups(plans):
        root = min(group)
        shared = set()
        for a in group:
            p = plans[a]
            rule = p["rule"]
            if rule not in p["choices"] or p["component"] != root:
                raise ValueError("invalid view selection")
            name = p["choices"][rule]
            if p["scope"] == "shared":
                shared.add(name)
            if rule == "update" and {s.update for s in p["stores"]} != {name.removesuffix("_view")}:
                raise ValueError("inconsistent update witnesses")
        if len(shared) > 1:
            raise ValueError("conflicting shared roles")


def emitted(objects, views):
    """Resolve selected mutable aliases to physical bytes in a particular layout."""
    by_address = {row["address"]: row for row in objects.values() if row["kind"] == "object"}
    occupied = {}
    for view in views:
        anchor = view["anchor"]
        row = by_address.get(anchor)
        if view.get("object") is not None and objects.get(view["object"]) is not row:
            raise ValueError("selected object disagrees with layout")
        if not row or not row["mutable"]:
            continue
        root = objects[row["backing"]]
        runs = root.get("runs") or [(root["address"], root["address"] + root["bytes"])]
        for a in view["targets"]:
            if a < anchor or a >= anchor + row["bytes"]:
                continue
            offset = packing.place(runs, a)
            if offset is None:
                raise ValueError("view target missing from backing")
            physical = (row["backing"], offset)
            if occupied.setdefault(a, physical) != physical:
                raise ValueError("inconsistent backing for shared target")
            if row["offset"] is not None and row["offset"] + a - anchor != offset:
                raise ValueError("view offset disagrees with layout")
    return occupied
